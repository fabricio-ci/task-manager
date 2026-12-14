"""Console: conversa com um agente (Claude Code, somente leitura) sobre as tasks.

A cada mensagem o agente recebe um retrato atual das tasks (estado, grupos, areas,
dependencias) e pode ler o codigo dos repos para opinar. Ele nao altera nada: devolve
a resposta e uma lista de acoes propostas, que voce aplica pela tela.
"""
import json
import subprocess
import sys
import threading
from pathlib import Path

from . import actions, claude_cli, config, db, gitutil, op, users
from . import areas as area_rules

LOG_DIR = db.DB_PATH.parent / "logs"
DESC_MAX = 900
HIST_MAX = 5            # eventos recentes (estado/alerta/erro) por task no retrato
HIST_LEN = 300
HIDDEN_STATES = ("mergeada", "fechada")

ACTION_TYPES = {
    "agrupar": "Agrupar",
    "desagrupar": "Desagrupar",
    "fila": "Colocar na fila",
    "backlog": "Voltar ao backlog",
    "dependencia": "Criar dependência",
    "priorizar": "Reordenar a fila",
}

SCHEMA = {
    "type": "object",
    "properties": {
        "resposta": {"type": "string"},
        "acoes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "tipo": {"type": "string", "enum": list(ACTION_TYPES)},
                    "ids": {"type": "array", "items": {"type": "integer"}},
                    "depende_de": {"type": "integer"},
                    "motivo": {"type": "string"},
                },
                "required": ["tipo", "ids"],
            },
        },
    },
    "required": ["resposta", "acoes"],
}

INSTRUCTIONS = """Voce e o assistente do Task Manager: um painel que enfileira tasks do OpenProject
e dispara agentes (Claude Code) para implementa-las, cada uma num worktree/branch com um MR.
Converse em portugues com o dev sobre as tasks abaixo: agrupar, priorizar, achar dependencias,
conflitos de area, o que da para rodar em paralelo, resumir, etc.

Regras do Task Manager:
- Grupo = tasks implementadas juntas num branch e num MR so (mesmo projeto). Agrupe quando
  mexem no mesmo codigo, uma completa a outra, ou separadas causariam conflito/retrabalho.
  Grupo so e montado/desfeito com as tasks em backlog, fila ou falhou.
- Areas = pastas/arquivos que a task deve tocar. Duas tasks ativas do mesmo repo com areas
  sobrepostas nao rodam ao mesmo tempo.
- Dependencia "#A depende de #B" (relacao follows no OpenProject): #A so libera depois do merge de #B.
- A fila e ordenada; o disparo segue a ordem.

O retrato abaixo e a fonte principal: estado, ultimo erro, historico recente (por que falhou,
quando voltou para a fila, alertas), ultima execucao e o log dela. Responda a partir dele;
so leia arquivos quando o retrato nao bastar, e va direto ao arquivo certo (log da execucao,
worktree ou codigo do repo) em vez de vasculhar pastas. Seja rapido: nunca faca Glob/Grep
na pasta que contem os repos e worktrees (sao centenas de pastas e a busca estoura o tempo).

Base de decisoes: se o CLAUDE.md do repo apontar um vault/cerebro de notas (decisoes,
arquitetura, contexto por servico), ele e a memoria das decisoes ja tomadas. Ao agrupar,
priorizar ou apontar dependencias, consulte a nota do servico envolvido (Grep pelo assunto na
pasta do servico, depois Read) e cite a decisao que pesou. "Contexto externo" numa task e a
nota que ela vai atualizar: duas tasks na mesma nota NAO conflitam por isso.

Voce NAO altera nada. Pode ler (Read, Grep, Glob) o codigo dos repositorios, os worktrees das
tasks e os logs das execucoes (stream-json do agente: um evento JSON por linha; o fim do
arquivo traz o resultado). Para mudar algo, proponha em `acoes` (o dev aplica com um clique):
- agrupar: ids = tasks a juntar (2+, mesmo projeto)
- desagrupar: ids = tasks a tirar do grupo (o lider desfaz o grupo inteiro)
- fila / backlog: ids = tasks a mover
- dependencia: ids = [task que espera], depende_de = task que precisa ser mergeada antes
- priorizar: ids = tasks que estao na fila, na nova ordem relativa (ocupam as mesmas posicoes)
Cada acao leva um `motivo` curto. So proponha acoes quando o dev pedir ou quando forem o
resultado natural do pedido; para perguntas, `acoes` = [].
Em `resposta`, texto curto e direto (markdown simples: listas, **negrito**, `codigo`);
cite tasks como #123."""


_turns = {}             # chat_id -> {"proc": Popen|None} do turno em andamento
_lock = threading.Lock()


class ConsoleError(Exception):
    pass


# --- retrato das tasks -------------------------------------------------------

def _scope_tasks(project):
    """Tasks abertas do escopo que o usuario corrente ve (dono da conversa)."""
    sql = f"SELECT * FROM task WHERE state NOT IN {HIDDEN_STATES}"
    params = ()
    if project:
        sql += " AND project = ?"
        params = (project,)
    tasks = db.query(sql + " ORDER BY project, state, queue_pos, op_id", params)
    seen = db.visible_ids(users.current(), tasks)
    return [t for t in tasks if t["op_id"] in seen]


def snapshot(project=None, with_description=True):
    """Texto com as tasks do escopo, para o prompt."""
    tasks = _scope_tasks(project)
    if not tasks:
        return "(nenhuma task aberta no Task Manager" + (f" para o projeto {project})" if project
                                                         else ")")
    ids = [t["op_id"] for t in tasks]
    marks = ",".join("?" * len(ids))
    areas = {}
    for a in db.query(f"SELECT task_id, path FROM area WHERE task_id IN ({marks}) ORDER BY path",
                      ids):
        areas.setdefault(a["task_id"], []).append(a["path"])
    deps = {}
    for d in db.query(f"SELECT d.task_id, d.depende_de, t.state FROM dep d LEFT JOIN task t "
                      f"ON t.op_id = d.depende_de WHERE d.task_id IN ({marks})", ids):
        deps.setdefault(d["task_id"], []).append(
            f"#{d['depende_de']} ({d['state'] or 'fora do Task Manager'})")
    members = {}
    for t in tasks:
        if t["grupo_de"]:
            members.setdefault(t["grupo_de"], []).append(t["op_id"])
    history = {}
    for ev in db.query(f"SELECT task_id, at, kind, msg FROM event WHERE task_id IN ({marks}) "
                       f"AND kind IN ('estado', 'alerta', 'erro') ORDER BY id DESC", ids):
        items = history.setdefault(ev["task_id"], [])
        if len(items) < HIST_MAX:
            msg = " ".join(ev["msg"].split())
            items.append(f"  {ev['at'].replace('T', ' ')} [{ev['kind']}] "
                         + (msg if len(msg) <= HIST_LEN else msg[:HIST_LEN] + "..."))
    runs = {}
    for r in db.query(f"SELECT * FROM run WHERE task_id IN ({marks}) AND kind NOT IN ('areas', 'revisao') "
                      "ORDER BY id", ids):
        runs[r["task_id"]] = r                      # fica a ultima de cada task
    fila = [t["op_id"] for t in sorted(tasks, key=lambda t: t["queue_pos"])
            if t["state"] == "fila" and not t["grupo_de"]]

    out = []
    if fila:
        out.append("Ordem da fila: " + ", ".join(f"#{i}" for i in fila))
    for t in tasks:
        state = t["state"]
        if state == "fila" and not t["grupo_de"]:
            state += f" ({'bloqueada: ' + t['block_reason'] if t['block_reason'] else 'liberada'})"
        lines = [f"### #{t['op_id']} [{t['project']}] {t['subject']}",
                 f"estado: {state} | prioridade: {t['priority'] or '-'} | "
                 f"OpenProject: {t['op_status'] or '-'} | responsavel: {t['assignee'] or '-'}"]
        if t["grupo_de"]:
            lines.append(f"grupo: membro do grupo de #{t['grupo_de']}")
        elif members.get(t["op_id"]):
            lines.append("grupo: lider de " + ", ".join(f"#{m}" for m in members[t["op_id"]]))
        mine = areas.get(t["op_id"], [])
        code = [a for a in mine if not area_rules.is_external(a)]
        lines.append("areas: " + (", ".join(code) or
                                  f"(ainda nao estimadas: {t['areas_status']})"))
        external = [a for a in mine if area_rules.is_external(a)]
        if external:
            lines.append("contexto externo (notas/decisoes, nao bloqueia): " + ", ".join(external))
        if deps.get(t["op_id"]):
            lines.append("depende de: " + ", ".join(deps[t["op_id"]]))
        if t["alert"]:
            lines.append(f"alerta: {t['alert']}")
        if t["last_error"]:
            lines.append(f"ultimo erro: {t['last_error']}")
        if not t["grupo_de"]:
            git = [f"{k}: {t[k]}" for k in ("branch", "worktree_path", "mr_url") if t[k]]
            if git:
                lines.append(" | ".join(git))
            pipe = db.pipeline_of(t)
            if pipe and t["state"] == "mr_aberto":
                jobs = ", ".join(j["name"] for j in pipe.get("jobs") or [])
                lines.append(f"pipeline do MR: {pipe['status']}"
                             + (f" (jobs que falharam: {jobs})" if jobs else ""))
        run = runs.get(t["op_id"])
        if run:
            res = _run_summary(run)
            lines.append(f"ultima execucao: {run['kind']} em {run['started_at'] or '?'}"
                         + (f", exit {run['exit_code']}" if run["exit_code"] is not None else
                            ", sem fim registrado")
                         + (f", resumo: {res}" if res else "")
                         + (f", log: {run['log_path']}" if run["log_path"] else ""))
        if history.get(t["op_id"]):
            lines.append("historico recente (mais novo primeiro):")
            lines.extend(history[t["op_id"]])
        if with_description:
            desc = " ".join((t["description"] or "").split())
            if len(desc) > DESC_MAX:
                desc = desc[:DESC_MAX] + "..."
            lines.append("descricao: " + (desc or "(sem descricao)"))
        out.append("\n".join(lines))
    return "\n\n".join(out)


def _run_summary(run):
    try:
        data = json.loads(run["result"]) if run["result"] else {}
    except ValueError:
        return run["result"][:HIST_LEN]
    if run["kind"] == "terminal":
        return ""                   # result guarda o comando, nao um resumo
    return (data.get("resumo") or "")[:HIST_LEN] if isinstance(data, dict) else ""


def build_prompt(chat, text, first):
    scope = f"projeto {chat['project']}" if chat["project"] else "todos os projetos"
    parts = []
    if first:
        parts.append(INSTRUCTIONS)
        parts.append(f"## Tasks abertas ({scope})\n\n" + snapshot(chat["project"]))
    else:
        parts.append(f"## Estado atual das tasks ({scope}; descricoes como na primeira "
                     f"mensagem)\n\n" + snapshot(chat["project"], with_description=False))
    parts.append("## Mensagem do dev\n\n" + text)
    return "\n\n".join(parts)


# --- conversa ----------------------------------------------------------------

def create(project=None, user_id=None):
    with db.tx() as conn:
        cur = conn.execute("INSERT INTO chat (created_at, project, user_id) VALUES (?, ?, ?)",
                           (db.now(), project or None, user_id))
        return cur.lastrowid


def get(chat_id):
    return db.one("SELECT * FROM chat WHERE id = ?", (chat_id,))


def messages(chat_id):
    rows = db.query("SELECT * FROM chat_msg WHERE chat_id = ? ORDER BY id", (chat_id,))
    for r in rows:
        r["acoes"] = json.loads(r["acoes"]) if r["acoes"] else []
    return rows


def is_busy(chat_id):
    with _lock:
        return chat_id in _turns


def delete(chat_id):
    cancel(chat_id)
    with db.tx() as conn:
        conn.execute("DELETE FROM chat_msg WHERE chat_id = ?", (chat_id,))
        conn.execute("DELETE FROM chat WHERE id = ?", (chat_id,))


def _cwd_and_dirs(chat):
    """cwd = repo do projeto (ou o primeiro); leitura extra: outros repos, worktrees, logs."""
    cfg = config.load()
    keys = [chat["project"]] if chat["project"] else list(cfg["projetos"])
    paths = [p["path"] for p in (config.project(cfg, k) for k in keys)
             if p and p["path"] and Path(p["path"]).is_dir()]
    paths += [t["worktree_path"] for t in _scope_tasks(chat["project"])
              if t["worktree_path"] and Path(t["worktree_path"]).is_dir()]
    runner_logs = db.DB_PATH.parent / "logs"
    if runner_logs.is_dir():
        paths.append(str(runner_logs))
    if not paths:
        return str(config.ROOT), []
    return paths[0], list(dict.fromkeys(paths[1:]))


def send(chat_id, text):
    """Grava a mensagem do dev e roda o turno do agente em background."""
    text = text.strip()
    chat = get(chat_id)
    if not chat:
        raise ConsoleError("conversa nao existe")
    if not text:
        raise ConsoleError("mensagem vazia")
    slot = {"proc": None}
    with _lock:
        if chat_id in _turns:
            raise ConsoleError("o agente ainda esta respondendo")
        _turns[chat_id] = slot          # reserva o turno antes da thread subir
    try:
        first = not db.one("SELECT 1 AS x FROM chat_msg WHERE chat_id = ? AND role = 'assistant'",
                           (chat_id,))
        prompt = build_prompt(chat, text, first)
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with db.tx() as conn:
            cur = conn.execute("INSERT INTO chat_msg (chat_id, at, role, text) "
                               "VALUES (?, ?, 'user', ?)", (chat_id, db.now(), text))
            log_path = LOG_DIR / f"chat-{chat_id}-{cur.lastrowid}.jsonl"
            conn.execute("UPDATE chat_msg SET log_path = ? WHERE id = ?",
                         (str(log_path), cur.lastrowid))
            if not chat["title"]:
                title = " ".join(text.split())
                conn.execute("UPDATE chat SET title = ? WHERE id = ?",
                             (title if len(title) <= 70 else title[:70] + "...", chat_id))
    except BaseException:
        _release(chat_id, slot)
        raise
    threading.Thread(target=_turn, args=(chat_id, slot, prompt, log_path),
                     name=f"tm-chat-{chat_id}", daemon=True).start()


def _short(value, size=120):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(text.split())
    return text if len(text) <= size else text[:size] + "..."


def progress(ev):
    """(fase, linhas) de um evento do stream-json, para o feedback ao vivo na tela."""
    if not isinstance(ev, dict):
        return None, []
    kind = ev.get("type")
    msg = ev.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    content = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
    if kind == "system" and ev.get("subtype") == "init":
        return "lendo o retrato das tasks", []
    if kind == "assistant":
        fase, lines = None, []
        for block in content:
            if block.get("type") == "text" and block.get("text", "").strip():
                fase = "pensando"
                lines.append(_short(block["text"], 300))
            elif block.get("type") == "tool_use":
                name = block.get("name", "?")
                if name == "StructuredOutput":
                    fase = "escrevendo a resposta"
                    continue
                inp = block.get("input") or {}
                arg = (inp.get("file_path") or inp.get("pattern") or inp.get("path")
                       or inp.get("description") or inp)
                fase = f"usando {name}"
                lines.append(f"› {name}: {_short(arg)}")
        return fase, lines
    if kind == "user" and any(b.get("type") == "tool_result" for b in content):
        return "analisando o resultado", []
    if kind == "result":
        return "concluido", []
    return None, []


def turn_started(chat_id):
    row = db.one("SELECT at FROM chat_msg WHERE chat_id = ? AND role = 'user' "
                 "ORDER BY id DESC LIMIT 1", (chat_id,))
    return row["at"] if row else None


def current_log(chat_id):
    row = db.one("SELECT log_path FROM chat_msg WHERE chat_id = ? AND role = 'user' "
                 "ORDER BY id DESC LIMIT 1", (chat_id,))
    return Path(row["log_path"]) if row and row["log_path"] else None


def _release(chat_id, slot):
    with _lock:
        if _turns.get(chat_id) is slot:
            del _turns[chat_id]


def _cancelled(chat_id, slot):
    with _lock:
        return _turns.get(chat_id) is not slot


def _turn(chat_id, slot, prompt, log_path):
    try:
        with users.acting_as(users.get((get(chat_id) or {}).get("user_id"))):
            _run_claude(chat_id, slot, prompt, log_path)
    except Exception as exc:  # noqa: BLE001 - erro vira mensagem na conversa
        if not _cancelled(chat_id, slot):
            _reply_error(chat_id, f"erro inesperado: {exc!r}")
    finally:
        _release(chat_id, slot)


def _reply_error(chat_id, msg):
    with db.tx() as conn:
        conn.execute("INSERT INTO chat_msg (chat_id, at, role, text) VALUES (?, ?, 'erro', ?)",
                     (chat_id, db.now(), msg))


def _run_claude(chat_id, slot, prompt, log_path):
    chat = get(chat_id)
    cwd, extra_dirs = _cwd_and_dirs(chat)
    cmd = [claude_cli.binary(), "-p", "--output-format", "stream-json", "--verbose",
           "--json-schema", json.dumps(SCHEMA),
           "--allowedTools", "Read,Grep,Glob",
           "--disallowedTools", "Edit,Write,Bash,PowerShell,NotebookEdit",
           *claude_cli.model_args("console")]
    for d in extra_dirs:
        cmd += ["--add-dir", d]
    if chat["session_id"]:
        cmd += ["--resume", chat["session_id"]]
    proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                            errors="replace", creationflags=gitutil.NO_WINDOW,
                            env=users.subprocess_env())
    with _lock:
        slot["proc"] = proc
    if _cancelled(chat_id, slot):       # cancelado enquanto subia
        _kill(proc)
        return
    proc.stdin.write(prompt)
    proc.stdin.close()

    result, tail = None, []
    with open(log_path, "w", encoding="utf-8") as fh:
        for line in proc.stdout:
            fh.write(line)
            fh.flush()
            try:
                ev = json.loads(line)
            except ValueError:
                tail = (tail + [line.rstrip()])[-20:]
                continue
            if isinstance(ev, dict) and ev.get("type") == "result":
                result = ev
    code = proc.wait()
    if _cancelled(chat_id, slot):
        return
    if code != 0 and not result:
        _reply_error(chat_id, f"o agente saiu com codigo {code}: " +
                     ("\n".join(tail)[-800:] or "sem saida"))
        return
    result = result or {}
    data = claude_cli.structured(result) or {}
    answer = data.get("resposta") or result.get("result") or "(sem resposta)"
    acoes = [a for a in data.get("acoes") or [] if isinstance(a, dict)
             and a.get("tipo") in ACTION_TYPES and isinstance(a.get("ids"), list)]
    with db.tx() as conn:
        if result.get("session_id"):
            conn.execute("UPDATE chat SET session_id = ? WHERE id = ?",
                         (result["session_id"], chat_id))
        role = "erro" if result.get("is_error") else "assistant"
        conn.execute("INSERT INTO chat_msg (chat_id, at, role, text, acoes, cost_usd) "
                     "VALUES (?, ?, ?, ?, ?, ?)",
                     (chat_id, db.now(), role, answer,
                      json.dumps(acoes, ensure_ascii=False) if acoes else None,
                      result.get("total_cost_usd")))


def _kill(proc):
    if proc and proc.poll() is None:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, creationflags=gitutil.NO_WINDOW)
        else:
            proc.kill()


def cancel(chat_id):
    with _lock:
        slot = _turns.pop(chat_id, None)
    if slot is not None:
        _kill(slot["proc"])
        _reply_error(chat_id, "resposta cancelada")


# --- acoes propostas ---------------------------------------------------------

def describe(acao):
    ids = " ".join(f"#{i}" for i in acao.get("ids", []))
    label = ACTION_TYPES.get(acao.get("tipo"), acao.get("tipo"))
    if acao.get("tipo") == "dependencia":
        return f"{label}: {ids} depende de #{acao.get('depende_de')}"
    if acao.get("tipo") == "priorizar":
        return f"{label}: " + " > ".join(f"#{i}" for i in acao.get("ids", []))
    return f"{label}: {ids}"


def _execute(acao):
    tipo, ids = acao["tipo"], [int(i) for i in acao.get("ids", [])]
    if not ids:
        raise ValueError("acao sem tasks")
    missing = [f"#{i}" for i in ids if not db.get_task(i)]
    if missing:
        raise ValueError(f"nao estao no Task Manager: {', '.join(missing)}")
    hidden = [f"#{i}" for i in ids if not db.can_see(users.current(), db.get_task(i))]
    if hidden:
        raise ValueError(f"tasks de outro usuario: {', '.join(hidden)}")
    if tipo == "agrupar":
        actions.group(ids)
    elif tipo == "desagrupar":
        for i in ids:
            if db.get_task(i)["grupo_de"] or db.one(
                    "SELECT 1 AS x FROM task WHERE grupo_de = ?", (i,)):
                actions.ungroup(i)
    elif tipo == "fila":
        for i in ids:
            state = db.get_task(db.lead_of(i))["state"]
            if state == "fila":
                continue
            if state not in ("backlog", "falhou"):
                raise ValueError(f"#{i} esta em '{state}'")
            actions.queue(i)
    elif tipo == "backlog":
        for i in ids:
            if db.get_task(db.lead_of(i))["state"] != "backlog":
                actions.backlog(i)
    elif tipo == "dependencia":
        if not acao.get("depende_de"):
            raise ValueError("dependencia sem 'depende_de'")
        for i in ids:
            actions.add_dependency(i, int(acao["depende_de"]))
    elif tipo == "priorizar":
        actions.prioritize(ids)
    else:
        raise ValueError(f"acao desconhecida: {tipo}")


def apply(msg_id, index):
    """Aplica a acao `index` da mensagem; grava o resultado na propria acao."""
    row = db.one("SELECT * FROM chat_msg WHERE id = ?", (msg_id,))
    if not row or not row["acoes"]:
        raise ConsoleError("mensagem sem acoes")
    acoes = json.loads(row["acoes"])
    if not 0 <= index < len(acoes):
        raise ConsoleError("acao nao existe")
    acao = acoes[index]
    if acao.get("status") == "aplicada":
        return acao
    try:
        _execute(acao)
        acao["status"], acao["erro"] = "aplicada", None
    except (db.GroupError, op.OpError, ValueError) as exc:
        acao["status"], acao["erro"] = "erro", str(exc)
    with db.tx() as conn:
        conn.execute("UPDATE chat_msg SET acoes = ? WHERE id = ?",
                     (json.dumps(acoes, ensure_ascii=False), msg_id))
        if acao["status"] == "aplicada":
            db.log_event(conn, None, "info", f"console: {describe(acao)}")
    return acao


def apply_all(msg_id):
    row = db.one("SELECT acoes FROM chat_msg WHERE id = ?", (msg_id,))
    for i, acao in enumerate(json.loads(row["acoes"]) if row and row["acoes"] else []):
        if acao.get("status") != "aplicada":
            apply(msg_id, i)
