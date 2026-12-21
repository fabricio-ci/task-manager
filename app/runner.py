"""Execucao de uma task: worktree + Claude Code headless (ou preparo para o terminal).

Um grupo de tasks roda como uma so: o lider da o worktree/branch, o prompt
traz todas as tasks e o agente abre um unico MR.

Dois modos de disparo:
  - agente:   o app roda `claude -p` no worktree e le o stream ate o fim;
  - terminal: o app so move o card e cria o worktree; voce roda o Claude no
              seu terminal e o merge_watch percebe o MR quando ele aparecer.
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from jinja2 import Template

from . import areas, claude_cli, config, db, gitutil, hosts, op, review, users

DATA_DIR = db.DB_PATH.parent
LOG_DIR = DATA_DIR / "logs"
PROMPT_DIR = DATA_DIR / "prompts"
HOOK_DIR = DATA_DIR / "hooks"
# Depois do evento `result` o agente ja respondeu; se o processo nao fecha (ex.: comando que
# ele deixou em segundo plano e travou), e encerrado apos esta folga e a resposta vale.
RESULT_GRACE_S = 30

_procs = {}          # op_id -> Popen do agente em execucao neste processo
_followups = {}      # op_id -> estado de origem da task com pedido ao agente em andamento
_active = set()      # op_ids com uma execucao em andamento (agente, verificacao ou entre os dois)
_cancelled = set()   # op_ids cancelados com a execucao ainda em andamento: nada mais sobe
_lock = threading.Lock()

FOLLOWUP_STATES = ("mr_aberto", "falhou")
CONFLICT_FIX = ("O MR esta em conflito com a branch base. Traga a base para o branch, resolva "
                "os conflitos e publique.")
PIPELINE_FIX = ("O pipeline do MR falhou. Descubra a causa pelos logs dos jobs, corrija e "
                "publique a correcao.")


class RunError(Exception):
    pass


def _register(op_id, proc):
    """Guarda o processo para o "Cancelar" encontrar. Se a task foi cancelada antes de o
    processo subir (ex.: durante a criacao do worktree), encerra-o na hora e devolve False."""
    with _lock:
        if op_id not in _cancelled:
            _procs[op_id] = proc
            return True
    _kill_proc(proc)
    return False


def cancelled(op_id):
    with _lock:
        return op_id in _cancelled


def is_live(op_id):
    with _lock:
        proc = _procs.get(op_id)
        if op_id in _followups or op_id in _active:     # em preparo, rodando ou verificando
            return True
    return proc is not None and proc.poll() is None


def worktree_target(task, pcfg, cfg):
    slug = gitutil.slugify(task["subject"])
    branch = cfg["branch_pattern"].format(id=task["op_id"], slug=slug)
    repo = Path(pcfg["path"])
    root = cfg["worktree_root"].format(repo_parent=repo.parent, repo=repo, data=DATA_DIR)
    return branch, Path(root) / f"wt-{task['op_id']}-{slug}"


def prepare_worktree(task, pcfg, cfg):
    """Cria (ou reaproveita) o worktree da task a partir de origin/<base>."""
    if task.get("worktree_path") and Path(task["worktree_path"]).exists():
        return task["branch"], Path(task["worktree_path"])
    branch, path = worktree_target(task, pcfg, cfg)
    repo, base = pcfg["path"], pcfg["base"]
    if path.exists():
        return branch, path
    gitutil.git(repo, "fetch", "origin", base, timeout=300)
    has_branch = gitutil.git(repo, "rev-parse", "--verify", "--quiet",
                             f"refs/heads/{branch}", check=False)
    if has_branch:
        gitutil.git(repo, "worktree", "add", str(path), branch, timeout=300)
    else:
        gitutil.git(repo, "worktree", "add", "-b", branch, str(path), f"origin/{base}",
                    timeout=300)
    linked, copied, errors = gitutil.link_shared(repo, path, pcfg["worktree_links"])
    if linked or copied or errors:
        with db.tx() as conn:
            db.update_task(conn, task["op_id"], links=json.dumps(linked) if linked else None)
            if linked or copied:
                db.log_event(conn, task["op_id"], "info", "worktree reaproveita do repo: "
                             + ", ".join([f"{r} (link)" for r in linked]
                                         + [f"{r} (copia)" for r in copied]))
            for err in errors:
                db.log_event(conn, task["op_id"], "alerta", f"nao reaproveitei {err}")
    return branch, path


def task_links(task):
    try:
        links = json.loads(task.get("links") or "[]")
    except ValueError:
        return []
    return links if isinstance(links, list) else []


def render_prompt(task, pcfg, branch, task_areas, tasks=None):
    """`tasks` = lider + membros do grupo (so o lider, se avulsa)."""
    cfg = config.load()
    tasks = tasks or [task]
    src = Path(pcfg["prompt"]) if pcfg["prompt"] else config.DEFAULT_PROMPT
    if not src.is_absolute():
        src = config.ROOT / src
    host = hosts.for_project(pcfg, cfg)
    return Template(src.read_text(encoding="utf-8")).render(
        id=task["op_id"], subject=task["subject"],
        descricao=task.get("description") or "(sem descricao)",
        tasks=[{"id": t["op_id"], "subject": t["subject"],
                "descricao": t.get("description") or "(sem descricao)"} for t in tasks],
        areas=task_areas, base=pcfg["base"], branch=branch, projeto=pcfg["key"],
        instrucao_mr=host.mr_instruction(tasks, branch),
        status_desenvolvido=cfg["status"]["desenvolvido"],
        check_cmd=str(pcfg["check_cmd"]).strip(), links=task_links(task))


def _uid():
    """Usuario em nome de quem a execucao corrente roda (None = ambiente da maquina)."""
    return (users.current() or {}).get("op_user_id")


def _check_profile(user, who="voce"):
    """No servidor a execucao usa as credenciais do dono: sem elas nem comeca."""
    if not config.server_mode():
        return
    falta = users.missing(user)
    if falta == ["login"]:
        raise RunError("execucao sem usuario: no servidor toda execucao precisa de um dono")
    if falta:
        raise RunError(f"perfil incompleto ({who}): falta {' e '.join(falta)}. "
                       "Preencha em Perfil")


def start(op_id, kind="agente", user=None):
    """Marca a task como executando (sincrono) e dispara o trabalho em background.

    `user` = quem disparou: vira o dono da task, e a execucao roda com as credenciais dele
    (no OpenProject, no git e no Claude). Se a task esta sem responsavel no OP, o card e
    atribuido a ele ao entrar em andamento."""
    cfg = config.load()
    task = db.get_task(op_id)
    if not task:
        raise RunError(f"task #{op_id} nao existe")
    if task["grupo_de"]:
        raise RunError(f"#{op_id} esta no grupo de #{task['grupo_de']}: execute pelo lider")
    if task["state"] not in ("fila", "falhou"):
        raise RunError(f"task #{op_id} esta em '{task['state']}'")
    if kind == "terminal" and config.server_mode():
        raise RunError("no servidor nao ha terminal: dispare o agente")
    pcfg = config.project(cfg, task["project"])
    if not pcfg or not pcfg["path"]:
        raise RunError(f"projeto '{task['project']}' sem repo configurado")
    if is_live(op_id):
        raise RunError(f"task #{op_id} ja tem agente rodando")
    _check_profile(user)
    owner = user["op_user_id"] if user else task["owner_id"]
    with db.tx() as conn:
        db.set_state(conn, op_id, "executando",
                     "agente disparado" if kind == "agente" else "preparada para o terminal",
                     alert=None, last_error=None, block_reason=None, owner_id=owner)
        if user:
            db.log_event(conn, op_id, "info", f"disparada por {user['nome'] or user['login']}")
    threading.Thread(target=_run, args=(op_id, kind), name=f"tm-run-{op_id}",
                     daemon=True).start()


def followup(op_id, text, user=None):
    """Manda um pedido ao agente de uma task ja implementada (MR aberto ou falhou).

    Retoma a sessao do Claude que implementou a task, no mesmo worktree/branch; se o
    pipeline do MR falhou, o pedido leva os jobs e o fim do log de cada um. A task
    fica 'executando' durante o pedido e depois volta para onde estava."""
    cfg = config.load()
    text = (text or "").strip()
    task = db.get_task(op_id)
    if not task:
        raise RunError(f"task #{op_id} nao existe")
    if task["grupo_de"]:
        raise RunError(f"#{op_id} esta no grupo de #{task['grupo_de']}: peca pelo lider")
    if task["state"] not in FOLLOWUP_STATES or not task["branch"]:
        raise RunError(f"task #{op_id} esta em '{task['state']}': so da para falar com o "
                       "agente de uma task ja implementada (MR aberto ou falhou)")
    if not text:
        raise RunError("escreva o pedido para o agente")
    pcfg = config.project(cfg, task["project"])
    if not pcfg or not pcfg["path"]:
        raise RunError(f"projeto '{task['project']}' sem repo configurado")
    task = _adopt(task, user)
    _check_owner(task)
    with _lock:
        if op_id in _followups or op_id in _active:
            raise RunError(f"task #{op_id} ja tem agente rodando")
        _followups[op_id] = task["state"]
    with db.tx() as conn:
        db.set_state(conn, op_id, "executando", "pedido ao agente: " + _one_line(text))
    threading.Thread(target=_run, args=(op_id, "correcao", text), name=f"tm-run-{op_id}",
                     daemon=True).start()


def answer(op_id, text, user=None):
    """Responde as perguntas que o agente deixou para o dev ('aguardando') e retoma a
    execucao na mesma sessao, do ponto em que parou."""
    text = (text or "").strip()
    task = db.get_task(op_id)
    if not task:
        raise RunError(f"task #{op_id} nao existe")
    if task["grupo_de"]:
        raise RunError(f"#{op_id} esta no grupo de #{task['grupo_de']}: responda pelo lider")
    if task["state"] != "aguardando":
        raise RunError(f"task #{op_id} esta em '{task['state']}': nao ha pergunta em aberto")
    if not text:
        raise RunError("escreva a resposta para o agente")
    if is_live(op_id):
        raise RunError(f"task #{op_id} ja tem agente rodando")
    task = _adopt(task, user)
    _check_owner(task)
    with db.tx() as conn:
        db.set_state(conn, op_id, "executando", "decisao do dev: " + _one_line(text),
                     perguntas=None)
    threading.Thread(target=_run, args=(op_id, "resposta", text), name=f"tm-run-{op_id}",
                     daemon=True).start()


def _adopt(task, user):
    """Task que ainda nao tem dono (rodou antes do multiusuario) passa a ser de quem pede."""
    if task["owner_id"] or not user:
        return task
    with db.tx() as conn:
        db.update_task(conn, task["op_id"], owner_id=user["op_user_id"])
    return {**task, "owner_id": user["op_user_id"]}


def _check_owner(task):
    """Pedido ou resposta retomam a sessao do dono da task, com as credenciais dele."""
    owner = users.get(task["owner_id"])
    _check_profile(owner, who=f"de {owner['nome'] or owner['login']}, dono da task"
                   if owner else "voce")


def _one_line(text, size=160):
    text = " ".join(text.split())
    return text if len(text) <= size else text[:size] + "..."


def _return_state(op_id):
    """Para onde a task volta se a execucao nao concluir: 'falhou', ou o estado em que
    estava quando o dev fez um pedido ao agente (o MR dela continua aberto)."""
    with _lock:
        return _followups.pop(op_id, "falhou")


def _fail(op_id, msg):
    if cancelled(op_id):        # o "Cancelar" ja decidiu o estado da task
        return
    state = _return_state(op_id)
    with db.tx() as conn:
        db.set_state(conn, op_id, state, msg, last_error=msg)


def move_op(op_id, status):
    """Move o card da task (e dos membros do grupo dela) no OpenProject."""
    with db.tx() as conn:
        ids = db.group_ids(conn, op_id)
    for tid in ids:
        try:
            prev, assignee, assignee_id = op.move(tid, status)
            with db.tx() as conn:
                db.update_task(conn, tid, op_status=status, assignee=assignee,
                               assignee_id=assignee_id)
                if prev != status:
                    db.log_event(conn, tid, "info", f"OpenProject: '{prev}' -> '{status}'")
        except op.OpError as exc:
            with db.tx() as conn:
                db.log_event(conn, tid, "alerta", f"nao consegui mover no OpenProject: {exc}")


def group_tasks(conn, lead_id):
    return [dict(conn.execute("SELECT * FROM task WHERE op_id = ?", (tid,)).fetchone())
            for tid in db.group_ids(conn, lead_id)]


def group_areas(conn, lead_id):
    out = []
    for tid in db.group_ids(conn, lead_id):
        out += [a for a in db.areas_of(conn, tid) if a not in out]
    return out


def _run(op_id, kind, text=None):
    with _lock:
        _active.add(op_id)
        _cancelled.discard(op_id)
    # a thread inteira roda em nome do dono da task: OP, git e Claude com as credenciais dele
    owner = users.get((db.get_task(op_id) or {}).get("owner_id"))
    try:
        with users.acting_as(owner):
            if kind == "correcao":
                _followup_steps(op_id, text)
            elif kind == "resposta":
                _answer_steps(op_id, text)
            else:
                _run_steps(op_id, kind)
    except Exception as exc:  # noqa: BLE001 - task nao pode ficar presa em 'executando'
        _kill(op_id)          # sem leitor, o agente ficaria orfao no worktree
        _fail(op_id, f"erro inesperado: {exc!r}")
    finally:
        with _lock:
            _active.discard(op_id)
            _cancelled.discard(op_id)


def _resume_context(op_id):
    """(task, pcfg, worktree, sessao a retomar) de uma task que ja teve execucao; None se
    o worktree nao pode ser recriado (a task ja foi marcada)."""
    cfg = config.load()
    task = db.get_task(op_id)
    pcfg = config.project(cfg, task["project"])
    try:
        _branch, wt = prepare_worktree(task, pcfg, cfg)     # recria se foi removido
    except (gitutil.GitError, subprocess.TimeoutExpired) as exc:
        _fail(op_id, f"falha ao recriar o worktree: {exc}")
        return None
    if str(wt) != task["worktree_path"]:
        with db.tx() as conn:
            db.update_task(conn, op_id, worktree_path=str(wt))
    last = db.one("SELECT session_id FROM run WHERE task_id = ? AND session_id IS NOT NULL "
                  "AND kind NOT IN ('areas', 'revisao') ORDER BY id DESC LIMIT 1", (op_id,))
    resume = last["session_id"] if last and session_file(wt, last["session_id"]).exists() \
        else None
    return task, pcfg, wt, resume


def _followup_steps(op_id, text):
    ctx = _resume_context(op_id)
    if ctx:
        task, pcfg, wt, resume = ctx
        prompt = followup_prompt(task, pcfg, text, hosts.for_project(pcfg, config.load()),
                                 resumed=bool(resume))
        _run_agent(op_id, pcfg, wt, prompt, kind="correcao", resume=resume)


def _answer_steps(op_id, text):
    ctx = _resume_context(op_id)
    if ctx:
        task, pcfg, wt, resume = ctx
        _run_agent(op_id, pcfg, wt, answer_prompt(task, pcfg, text, resumed=bool(resume)),
                   resume=resume)


def _fresh_session_intro(task, pcfg, done="ja implementada"):
    """Abertura para um agente novo quando a sessao original nao existe mais nesta maquina
    (rodou em outra, transcript apagado): ele recebe o pedido original para se situar."""
    original = PROMPT_DIR / f"{task['op_id']}.md"
    return (
        f"Voce esta retomando uma task {done} neste worktree (branch "
        f"`{task['branch']}`, criado de `origin/{pcfg['base']}`). Antes de mexer, veja o "
        f"que ja foi feito: `git log origin/{pcfg['base']}..HEAD` e o diff contra a base."
        + (f"\n\n<pedido_original>\n{original.read_text(encoding='utf-8')}\n</pedido_original>"
           if original.exists() else f"\n\nTask #{task['op_id']}: {task['subject']}"))


def answer_prompt(task, pcfg, text, resumed):
    parts = [] if resumed else [_fresh_session_intro(task, pcfg, "que parou numa pergunta ao dev")]
    parts.append("## Decisao do dev\n\n" + text)
    parts.append(
        "## Como continuar\n\n"
        f"- Continue a task de onde parou, neste worktree, no branch `{task['branch']}`, "
        "seguindo as decisoes acima.\n"
        "- A entrega segue as mesmas regras do pedido original: testes, commit, push, MR/PR "
        "aberto, sem merge.\n"
        "- Se aparecer outra decisao que e do dev, pare e pergunte de novo, do mesmo jeito.\n"
        "- Termine com UMA linha contendo so o JSON final, como no pedido original:\n\n"
        '{"status": "ok" ou "falhou" ou "precisa_decisao", "mr_url": "<url do MR/PR ou null>", '
        '"resumo": "<1-3 frases>", "perguntas": [<so com precisa_decisao>]}')
    return "\n\n".join(parts)


def followup_prompt(task, pcfg, text, host, resumed):
    parts = [] if resumed else [_fresh_session_intro(task, pcfg)]
    parts.append("## Pedido do dev\n\n" + text)
    pipe = db.pipeline_of(task)
    if pipe and pipe.get("status") == "falhou":
        lines = [f"## Pipeline do MR: falhou\n\n{pipe.get('url') or ''}".rstrip()]
        for job in pipe.get("jobs") or []:
            stage = f" (stage {job['stage']})" if job.get("stage") else ""
            lines.append(f"### Job `{job['name']}`{stage}: {job.get('url') or ''}".rstrip())
            log = host.job_log(job)
            lines.append(f"Fim do log do job:\n\n<log>\n{log}\n</log>" if log else
                         "(log nao disponivel aqui: consulte o job pela URL ou pelo CLI do host)")
        parts.append("\n\n".join(lines))
    conflicts = db.conflict_of(task)
    if conflicts:
        parts.append(
            f"## Conflito com a base\n\nO branch conflita com `origin/{pcfg['base']}` em:\n"
            + "\n".join(f"- `{f}`" for f in conflicts[:30])
            + f"\n\nRode `git fetch origin` e `git merge origin/{pcfg['base']}` (merge, nao "
            "rebase: o branch ja foi publicado). Resolva cada conflito preservando as duas "
            "intencoes: a desta task e a do que entrou na base. Nao descarte o lado da base para "
            "\"fazer passar\". Depois rode os testes do que foi tocado.")
    mr = f"O MR/PR {task['mr_url']} ja existe" if task["mr_url"] else "O branch ja foi publicado"
    parts.append(
        "## Como responder\n\n"
        f"- Trabalhe neste worktree, no branch `{task['branch']}`. {mr} e se atualiza com o "
        "push: nao abra outro MR/PR, nao faca force-push nem merge.\n"
        "- Se alterar codigo: rode os testes/lint do que mudou, faca commit e `git push`.\n"
        "- Se o pedido for so uma pergunta, responda em texto e nao altere nada.\n"
        "- Se alterou algo (ou tentou e nao conseguiu), termine com UMA linha contendo so este "
        'JSON (sem bloco de codigo):\n\n{"status": "ok" ou "falhou", "mr_url": "<url do MR/PR ou '
        'null>", "resumo": "<1-3 frases do que foi feito ou do que impediu>"}')
    return "\n\n".join(parts)


def _run_steps(op_id, kind):
    cfg = config.load()
    task = db.get_task(op_id)
    pcfg = config.project(cfg, task["project"])
    move_op(op_id, cfg["status"]["em_andamento"])
    if cancelled(op_id):
        return
    try:
        branch, wt = prepare_worktree(task, pcfg, cfg)
    except (gitutil.GitError, subprocess.TimeoutExpired) as exc:
        _fail(op_id, f"falha ao criar worktree: {exc}")
        return
    with db.tx() as conn:
        db.update_task(conn, op_id, branch=branch, worktree_path=str(wt))
        task_areas = group_areas(conn, op_id)
        tasks = group_tasks(conn, op_id)
    prompt = render_prompt(tasks[0], pcfg, branch, task_areas, tasks)
    PROMPT_DIR.mkdir(parents=True, exist_ok=True)
    prompt_file = PROMPT_DIR / f"{op_id}.md"
    prompt_file.write_text(prompt, encoding="utf-8")

    if kind == "terminal":
        session_id = str(uuid.uuid4())
        with db.tx() as conn:
            conn.execute("INSERT INTO run (task_id, kind, started_at, session_id, result) "
                         "VALUES (?, ?, ?, ?, ?)",
                         (op_id, "terminal", db.now(), session_id,
                          terminal_command(wt, prompt_file, session_id)))
            db.log_event(conn, op_id, "info", f"worktree pronto em {wt}")
        return
    _run_agent(op_id, pcfg, wt, prompt)


def terminal_command(wt, prompt_file, session_id=None):
    sid = f" --session-id {session_id}" if session_id else ""
    return f'cd "{wt}"; claude{sid} (Get-Content -Raw -Encoding utf8 "{prompt_file}")'


def claude_projects_dir():
    """Transcripts do Claude Code: no modo servidor, no CLAUDE_CONFIG_DIR do usuario corrente."""
    base = users.claude_config_dir() or os.environ.get("CLAUDE_CONFIG_DIR") \
        or Path.home() / ".claude"
    return Path(base) / "projects"


def session_file(worktree_path, session_id):
    """Transcript de uma sessao do Claude Code rodada com cwd = worktree."""
    folder = claude_projects_dir() / re.sub(r"[^A-Za-z0-9]", "-", str(worktree_path))
    return folder / f"{session_id}.jsonl"


def session_log(run, worktree_path):
    """Transcript que o Claude Code grava para uma sessao rodada no terminal.

    Fica em ~/.claude/projects/<cwd com nao-alfanumericos trocados por '-'>/<sessao>.jsonl.
    Sem o arquivo da sessao (comando antigo, sem --session-id, ou `claude --resume`
    que abriu outra), vale o transcript mais recente do worktree desde o disparo."""
    if not worktree_path:
        return None
    folder = session_file(worktree_path, "x").parent
    if run.get("session_id") and session_file(worktree_path, run["session_id"]).exists():
        return session_file(worktree_path, run["session_id"])
    since = datetime.fromisoformat(run["started_at"]).timestamp() - 60
    files = [f for f in folder.glob("*.jsonl") if f.stat().st_mtime >= since] \
        if folder.is_dir() else []
    return max(files, key=lambda f: f.stat().st_mtime, default=None)


def hook_settings(op_id):
    """Arquivo de settings extras do Claude Code para o agente da task: o hook que barra,
    antes de acontecer, a edicao de arquivo de outra task (app/area_hook.py).

    Vai em arquivo, e nao como JSON na linha de comando: as aspas do JSON nao sobrevivem a
    um `claude.cmd`. Caminhos com '/': o comando do hook passa por um shell."""
    script = Path(__file__).with_name("area_hook.py")
    command = " ".join(f'"{Path(p).as_posix()}"' for p in (sys.executable, script)) \
        + f" {int(op_id)} " \
        + " ".join(f'"{Path(p).resolve().as_posix()}"' for p in (db.DB_PATH, config.CONFIG_PATH))
    HOOK_DIR.mkdir(parents=True, exist_ok=True)
    path = HOOK_DIR / f"{int(op_id)}.json"
    path.write_text(json.dumps({"hooks": {"PreToolUse": [{
        "matcher": "Edit|Write|MultiEdit|NotebookEdit",
        "hooks": [{"type": "command", "command": command, "timeout": 15}]}]}}, indent=1),
        encoding="utf-8")
    return str(path)


def _exec_agent(op_id, pcfg, wt, prompt, kind, resume):
    """Uma execucao do `claude -p` no worktree, lida ate o fim. Devolve o que ela disse
    (None se o processo nem iniciou; a task ja foi marcada)."""
    if cancelled(op_id):
        return None
    session_id = resume or str(uuid.uuid4())
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with db.tx() as conn:
        cur = conn.execute("INSERT INTO run (task_id, kind, started_at, session_id, user_id) "
                           "VALUES (?, ?, ?, ?, ?)", (op_id, kind, db.now(), session_id,
                                                      _uid()))
        run_id = cur.lastrowid
        log_path = LOG_DIR / f"{op_id}-{run_id}.jsonl"
        conn.execute("UPDATE run SET log_path = ? WHERE id = ?", (str(log_path), run_id))

    cfg = config.load()
    limit = max(0, float(cfg["timeout_min"])) * 60      # 0 = sem limite
    quiet = max(0, float(cfg["silencio_min"])) * 60
    budget = max(0, float(cfg["max_custo_usd"]))
    cmd = [claude_cli.binary(), "-p", "--output-format", "stream-json", "--verbose",
           "--resume" if resume else "--session-id", session_id,
           "--permission-mode", pcfg["permission_mode"],
           "--allowedTools", ",".join(pcfg["allowed_tools"]),
           *claude_cli.model_args("pedido" if kind == "correcao" else "implementar")]
    if budget:
        cmd += ["--max-budget-usd", f"{budget:g}"]
    if cfg["trava_areas"]:
        cmd += ["--settings", hook_settings(op_id)]
    try:
        proc = subprocess.Popen(cmd, cwd=wt, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                errors="replace", creationflags=gitutil.NO_WINDOW,
                                env=users.subprocess_env())
    except OSError as exc:
        with db.tx() as conn:
            conn.execute("UPDATE run SET finished_at = ? WHERE id = ?", (db.now(), run_id))
        _fail(op_id, f"nao consegui iniciar o claude: {exc}")
        return None
    if not _register(op_id, proc):      # cancelada enquanto o processo subia
        proc.wait()
        with db.tx() as conn:
            conn.execute("UPDATE run SET finished_at = ?, pid = ? WHERE id = ?",
                         (db.now(), proc.pid, run_id))
        return None
    with db.tx() as conn:
        conn.execute("UPDATE run SET pid = ? WHERE id = ?", (proc.pid, run_id))
    proc.stdin.write(prompt)
    proc.stdin.close()

    # agente travado nao pode segurar a vaga para sempre: passou do tempo total, ou ficou
    # tempo demais sem emitir nenhum evento, morre
    started = last_event = time.monotonic()
    done, stopped_by = threading.Event(), []

    def watch():
        while not done.wait(1):
            now = time.monotonic()
            if limit and now - started > limit:
                stopped_by.append("tempo")
            elif quiet and now - last_event > quiet:
                stopped_by.append("silencio")
            else:
                continue
            _kill_proc(proc)
            return

    def close_after_result():
        if not done.wait(RESULT_GRACE_S) and proc.poll() is None:
            stopped_by.append("pos_resultado")
            _kill_proc(proc)

    if limit or quiet:
        threading.Thread(target=watch, name=f"tm-watch-{op_id}", daemon=True).start()
    result_event, texts = None, []
    try:
        with open(log_path, "w", encoding="utf-8") as fh:
            for line in proc.stdout:
                last_event = time.monotonic()
                fh.write(line)
                fh.flush()
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                if ev.get("type") == "result":
                    if result_event is None:
                        threading.Thread(target=close_after_result, daemon=True,
                                         name=f"tm-result-{op_id}").start()
                    result_event = ev
                # 'message' nem sempre e objeto (ex.: system/permission_denied traz texto)
                msg = ev.get("message")
                content = msg.get("content") if isinstance(msg, dict) else None
                for block in content if isinstance(content, list) else []:
                    if isinstance(block, dict) and block.get("type") == "text":
                        texts.append(block["text"])
        code = proc.wait()
    finally:
        done.set()
    with _lock:
        _procs.pop(op_id, None)
    result_event = result_event or {}
    stopped = None      # limite (tempo, silencio ou custo) que encerrou a execucao
    if "tempo" in stopped_by:
        stopped = f"passou do limite de {cfg['timeout_min']:g} min e foi encerrado"
    elif "silencio" in stopped_by:
        stopped = f"ficou {cfg['silencio_min']:g} min sem dar sinal e foi encerrado"
    elif "budget" in str(result_event.get("subtype") or ""):
        stopped = f"atingiu o limite de custo de US$ {budget:g}"

    # encerrado so por nao fechar depois de responder: a execucao terminou de fato
    after_result = "pos_resultado" in stopped_by and not stopped
    if after_result:
        with db.tx() as conn:
            db.log_event(conn, op_id, "alerta", f"o agente respondeu mas o processo nao fechou "
                         f"em {RESULT_GRACE_S} s (comando em segundo plano?): encerrado")
    transcript = "\n".join(texts)
    final_text = result_event.get("result") or transcript
    data = claude_cli.extract_json(final_text) or {}
    session_id = result_event.get("session_id") or session_id   # --resume pode abrir outra
    with db.tx() as conn:
        conn.execute("UPDATE run SET finished_at = ?, exit_code = ?, cost_usd = ?, result = ?, "
                     "session_id = ? WHERE id = ?",
                     (db.now(), code, result_event.get("total_cost_usd"),
                      json.dumps(data, ensure_ascii=False) if data else None, session_id, run_id))
    return {"code": code, "result": result_event, "final_text": final_text, "data": data,
            "stopped": stopped, "session_id": session_id,
            "clean": (code == 0 or after_result) and not result_event.get("is_error")
            and not stopped,
            "mr_url": data.get("mr_url") or claude_cli.find_mr_url(final_text)
            or claude_cli.find_mr_url(transcript)}


def _run_agent(op_id, pcfg, wt, prompt, kind="agente", resume=None):
    """Roda o agente ate um desfecho: MR aberto, pergunta ao dev, resposta ou falha.

    `resume` = sessao do Claude a retomar. O "ok" do agente passa por dois juizes antes de
    valer, quando o projeto os liga:
      - `check_cmd`: o comando precisa sair com 0 no worktree; se falhar, a saida volta ao
        agente (`check_tentativas` vezes) antes de a task ser dada como falha;
      - `revisor`: um agente somente leitura confere a entrega contra o pedido; achado grave
        volta ao agente (`revisor_rodadas` vezes). Nao reprova a task: o que sobrar fica
        a vista no card, para quem revisa o MR."""
    followup = kind == "correcao"       # pedido do dev: pode terminar so com uma resposta
    fixes, rounds, mr_url, good, fixing_review = 0, 0, None, None, False
    while True:
        out = _exec_agent(op_id, pcfg, wt, prompt, kind, resume)
        if out is None:
            return
        if db.get_task(op_id)["state"] != "executando":     # cancelada no meio do caminho
            _return_state(op_id)
            return
        mr_url = out["mr_url"] or mr_url
        data = out["data"]
        delivered = bool(out["clean"] and (data.get("status") == "ok" or (
            not data and (out["mr_url"] or fixes or rounds))))
        if not delivered:
            if fixing_review and good:
                # a entrega anterior ja tinha passado: os achados ficam para a revisao humana
                with db.tx() as conn:
                    db.log_event(conn, op_id, "alerta", "o agente nao aplicou a revisao: " + (
                        out["stopped"] or _one_line(data.get("resumo") or "sem resposta")))
                _settle(op_id, good, followup, mr_url, True)
            else:
                _settle(op_id, out, followup, mr_url, False)
            return
        fixing_review = False
        if str(pcfg["check_cmd"]).strip():
            check = run_check(op_id, pcfg, wt)
            if db.get_task(op_id)["state"] != "executando":     # cancelada na verificacao
                _return_state(op_id)
                return
            if not check["ok"]:
                tries = max(0, int(pcfg["check_tentativas"]))
                if fixes >= tries:
                    _settle(op_id, out, followup, mr_url, False, failure=check["motivo"])
                    return
                fixes += 1
                with db.tx() as conn:
                    db.log_event(conn, op_id, "alerta", f"{check['motivo']}: devolvido ao "
                                 f"agente (correcao {fixes} de {tries})")
                prompt, kind, resume = check_fix_prompt(db.get_task(op_id), check), \
                    "correcao", out["session_id"]
                continue
        good = out
        if pcfg["revisor"] and not followup:
            verdict = run_review(op_id, pcfg, wt, rounds)
            if db.get_task(op_id)["state"] != "executando":     # cancelada na revisao
                _return_state(op_id)
                return
            limit = max(0, int(pcfg["revisor_rodadas"]))
            if verdict and verdict["veredito"] == "corrigir" and rounds < limit:
                rounds += 1
                fixing_review = True
                with db.tx() as conn:
                    db.log_event(conn, op_id, "alerta", "revisao pediu mudancas: devolvido ao "
                                 f"agente (rodada {rounds} de {limit})")
                prompt, kind, resume = review.fix_prompt(db.get_task(op_id), verdict), \
                    "correcao", out["session_id"]
                continue
        _settle(op_id, out, followup, mr_url, True)
        return


def _run_tool(op_id, cmd, cwd, text, timeout):
    """Processo auxiliar (revisor) com a entrada em `text`; "Cancelar" tambem o encerra.
    Devolve (exit code | None se passou do tempo ou nao iniciou, stdout)."""
    try:
        proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                errors="replace", creationflags=gitutil.NO_WINDOW,
                                env=users.subprocess_env())
    except OSError as exc:
        return None, str(exc)
    if not _register(op_id, proc):
        proc.communicate()
        return None, "cancelada"
    try:
        out, err = proc.communicate(text, timeout=timeout)
        code = proc.returncode
    except subprocess.TimeoutExpired:
        _kill_proc(proc)
        out, err = proc.communicate()
        code = None
    with _lock:
        _procs.pop(op_id, None)
    return code, out if code == 0 else (out or err or "")


def run_review(op_id, pcfg, wt, round_no=0):
    """Revisor independente sobre a entrega no worktree. Guarda o resultado na task e
    devolve a revisao, ou None se ela nao concluiu (o que nunca segura a task)."""
    cfg = config.load()
    with db.tx() as conn:
        tasks = group_tasks(conn, op_id)
        db.log_event(conn, op_id, "info", "revisao independente: rodando")
    delivery = review.collect(wt, pcfg["base"])
    started = db.now()
    code, stdout = _run_tool(
        op_id, review.command(max(0, float(cfg["max_custo_usd"]))), wt,
        review.build_prompt(tasks, pcfg["base"], delivery),
        max(1, float(pcfg["revisor_timeout_min"])) * 60)
    verdict, cost = review.parse(stdout) if code == 0 else (None, None)
    with db.tx() as conn:
        if cost is not None:        # entra na tela de Custos, como as outras execucoes
            conn.execute("INSERT INTO run (task_id, kind, started_at, finished_at, cost_usd, "
                         "user_id) VALUES (?, 'revisao', ?, ?, ?, ?)",
                         (op_id, started, db.now(), cost, _uid()))
        if not verdict:
            why = "passou do limite de tempo" if code is None else \
                _one_line(stdout or f"exit {code}", 200) if code else "resposta fora do formato"
            db.log_event(conn, op_id, "alerta", f"revisao independente nao concluiu: {why}")
            return None
        verdict.update(sha=delivery["sha"], em=db.now(), rodada=round_no + 1,
                       diff_cortado=delivery["truncated"])
        db.update_task(conn, op_id, revisao=json.dumps(verdict, ensure_ascii=False))
        serious = sum(1 for f in verdict["achados"] if f["gravidade"] != "menor")
        db.log_event(conn, op_id, "info" if verdict["veredito"] == "aprovar" else "alerta",
                     "revisao independente: " + (
                         "aprovou" if verdict["veredito"] == "aprovar"
                         else f"pediu mudancas ({serious} achado(s) grave(s))"))
    return verdict


def run_check(op_id, pcfg, wt):
    """Roda o comando de verificacao do projeto no worktree e guarda o resultado na task,
    junto com o commit em que rodou: o juiz da entrega e o comando, nao o agente."""
    cmd = str(pcfg["check_cmd"]).strip()
    minutes = max(0.01, float(pcfg["check_timeout_min"]))
    sha = gitutil.git(wt, "rev-parse", "HEAD", check=False)
    # alteracao sem commit: o que o comando mede nao e o que esta no branch
    dirty = bool(gitutil.git(wt, "status", "--porcelain", "--untracked-files=no", check=False))
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"{op_id}-check.log"
    with db.tx() as conn:
        db.log_event(conn, op_id, "info", f"verificacao: rodando `{cmd}`")
    code, reason = None, None
    with open(log_path, "wb") as fh:
        try:
            proc = subprocess.Popen(cmd, cwd=wt, shell=True, stdin=subprocess.DEVNULL, stdout=fh,
                                    stderr=subprocess.STDOUT, creationflags=gitutil.NO_WINDOW,
                                    env=users.subprocess_env())
        except OSError as exc:
            reason = f"nao consegui rodar a verificacao: {exc}"
        else:
            # "Cancelar" tambem encerra a verificacao
            if not _register(op_id, proc):
                proc.wait()
            try:
                code = proc.wait(timeout=minutes * 60)
            except subprocess.TimeoutExpired:
                _kill_proc(proc)
                proc.wait()
                reason = f"verificacao passou do limite de {minutes:g} min: `{cmd}`"
            with _lock:
                _procs.pop(op_id, None)
    if reason is None and code != 0:
        reason = f"verificacao falhou: `{cmd}` saiu com {code}"
    output = log_path.read_bytes().decode("utf-8", errors="replace")
    check = {"ok": reason is None, "exit": code, "cmd": cmd, "sha": sha, "sujo": dirty,
             "em": db.now(), "motivo": reason, "saida": output[-6000:]}
    with db.tx() as conn:
        db.update_task(conn, op_id, verificacao=json.dumps(check, ensure_ascii=False))
        if check["ok"]:
            db.log_event(conn, op_id, "info", f"verificacao passou em {sha[:8]}")
    return check


def check_fix_prompt(task, check):
    parts = [
        "## Verificacao automatica falhou\n\n"
        "Depois da sua entrega, o Task Manager rodou neste worktree o comando de verificacao "
        f"do projeto:\n\n    {check['cmd']}\n\n{check['motivo']}. Fim da saida:\n\n"
        f"<saida>\n{check['saida'].strip() or '(sem saida)'}\n</saida>"]
    if check["sujo"]:
        parts.append("Ha alteracoes sem commit no worktree: o que faz parte da entrega precisa "
                     "estar no commit.")
    parts.append(
        "## Como responder\n\n"
        "- Corrija a causa. Nao desative, pule nem afrouxe teste ou regra de lint para passar.\n"
        "- Rode o mesmo comando ate ele passar: o Task Manager roda de novo depois de voce.\n"
        f"- Faca commit e `git push` no branch `{task['branch']}`. Nao abra outro MR/PR, nao "
        "faca force-push nem merge.\n"
        "- Termine com UMA linha contendo so este JSON (sem bloco de codigo):\n\n"
        '{"status": "ok" ou "falhou", "mr_url": "<url do MR/PR ou null>", "resumo": "<1-3 '
        'frases do que foi feito ou do que impediu>"}')
    return "\n\n".join(parts)


def _questions(data):
    """Perguntas ao dev no JSON final do agente: [{pergunta, opcoes, padrao}]."""
    raw = data.get("perguntas") or data.get("pergunta") or []
    if isinstance(raw, (str, dict)):
        raw = [raw]
    out = []
    for q in raw if isinstance(raw, list) else []:
        if isinstance(q, str):
            q = {"pergunta": q}
        if not isinstance(q, dict) or not str(q.get("pergunta") or "").strip():
            continue
        opts = q.get("opcoes") if isinstance(q.get("opcoes"), list) else []
        out.append({"pergunta": str(q["pergunta"]).strip(),
                    "opcoes": [str(o).strip() for o in opts if str(o).strip()][:6],
                    "padrao": str(q.get("padrao") or "").strip() or None})
    return out[:8]


def _settle(op_id, out, followup, mr_url, delivered, failure=None):
    """Desfecho da execucao. `delivered` = o agente entregou (e a verificacao, se ha uma,
    passou); `failure` = motivo de a verificacao ter reprovado a entrega."""
    cfg = config.load()
    data, result = out["data"], out["result"]
    questions = _questions(data) if out["clean"] and data.get("status") == "precisa_decisao" \
        else []
    with db.tx() as conn:
        task = db.get_task(op_id)
        back = _return_state(op_id)
        if task["state"] != "executando":   # cancelada no meio do caminho
            return
        mr_url = mr_url or task["mr_url"]
        if delivered:
            # pipeline=None: o resultado guardado era do commit anterior
            db.set_state(conn, op_id, "mr_aberto", data.get("resumo") or "agente concluiu",
                         mr_url=mr_url, last_error=None, pipeline=None, conflito=None)
        elif questions:
            db.set_state(conn, op_id, "aguardando",
                         "agente pediu uma decisao: " + _one_line(questions[0]["pergunta"]),
                         perguntas=json.dumps({"em": db.now(), "itens": questions},
                                              ensure_ascii=False),
                         last_error=None, mr_url=mr_url)
        elif followup and out["clean"] and not data and not failure:
            # so respondeu (pergunta do dev): nada mudou, a task volta para onde estava
            db.set_state(conn, op_id, back,
                         "agente respondeu: " + _one_line(out["final_text"], 300))
        else:
            reason = failure or out["stopped"] or data.get("resumo") or result.get("subtype") \
                or f"exit {out['code']}"
            db.set_state(conn, op_id, back, reason if failure else
                         f"agente nao concluiu: {reason}", last_error=reason, mr_url=mr_url)
    if delivered:
        move_op(op_id, cfg["status"]["desenvolvido"])
        from . import scheduler             # import tardio: o scheduler importa o runner
        scheduler.kick("merge")             # ja busca o pipeline do commit novo


def _kill_proc(proc):
    if proc and proc.poll() is None:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, creationflags=gitutil.NO_WINDOW)
        else:
            proc.kill()


def _kill(op_id):
    with _lock:
        proc = _procs.pop(op_id, None)
    _kill_proc(proc)


def _pid_alive(pid):
    if not pid:
        return False
    if sys.platform == "win32":     # os.kill no Windows encerra o processo: so consulta
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, errors="replace",
                             creationflags=gitutil.NO_WINDOW).stdout
        return f'"{pid}"' in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


INTERRUPTED = "execucao interrompida: o Task Manager foi encerrado com o agente rodando"


def recover_interrupted():
    """Na subida do app, antes dos loops: nenhum agente deste processo esta rodando,
    entao o que ficou 'em andamento' sobrou de um encerramento no meio do caminho.

    Task 'executando' sem ser de terminal sai da coluna (senao ocuparia a vaga do
    max_paralelo para sempre): volta para onde estava, se era um pedido ao agente, ou
    vai para 'falhou'. Nada e disparado de novo sozinho."""
    stuck = []
    for t in db.query("SELECT op_id FROM task WHERE state = 'executando' AND grupo_de IS NULL"):
        last = db.one("SELECT kind, pid, finished_at FROM run WHERE task_id = ? "
                      "AND kind NOT IN ('areas', 'revisao') ORDER BY id DESC LIMIT 1", (t["op_id"],))
        if last and last["kind"] == "terminal":
            continue                # roda no terminal do dev: sem processo nosso
        # o agente perde o stdout quando o app morre e costuma morrer junto; se o PID
        # ainda existe (pode ser outro processo que reusou o numero), so avisamos
        alive = bool(last) and not last["finished_at"] and _pid_alive(last["pid"])
        stuck.append((t["op_id"], last, alive))
    with db.tx() as conn:
        conn.execute("UPDATE task SET areas_status = 'pendente' WHERE areas_status = 'estimando'")
        conn.execute(
            "UPDATE run SET finished_at = ?, result = ? WHERE finished_at IS NULL "
            "AND kind IN ('agente', 'correcao')",
            (db.now(), json.dumps({"status": "falhou", "resumo": INTERRUPTED})))
        for op_id, last, alive in stuck:
            ev = conn.execute("SELECT msg FROM event WHERE task_id = ? AND kind = 'estado' "
                              "AND msg LIKE '% -> executando%' ORDER BY id DESC LIMIT 1",
                              (op_id,)).fetchone()
            origin = ev["msg"].split(" -> ")[0] if ev else ""
            followup_run = bool(last) and last["kind"] == "correcao"
            state = origin if followup_run and origin in FOLLOWUP_STATES else "falhou"
            msg = INTERRUPTED + (f" (o processo {last['pid']} ainda existe: confira antes de "
                                 "disparar de novo)" if alive else "")
            db.set_state(conn, op_id, state, msg, last_error=msg)
    return [op_id for op_id, _last, _alive in stuck]


def cancel(op_id):
    state = _return_state(op_id)    # antes do kill: o _finish do agente morto nao decide
    with _lock:
        if op_id in _active:        # a thread ainda pode subir um processo: nao deixa
            _cancelled.add(op_id)
    _kill(op_id)
    with db.tx() as conn:
        if state == "falhou":
            db.set_state(conn, op_id, state, "cancelada pelo usuario", last_error="cancelada",
                         perguntas=None)
        else:
            db.set_state(conn, op_id, state, "pedido ao agente cancelado")


def remove_worktree(op_id):
    task = db.get_task(op_id)
    pcfg = config.project(config.load(), task["project"])
    if not task["worktree_path"]:
        return
    # antes de tudo: o `git worktree remove` segue a junction e apagaria a pasta do repo
    gitutil.unlink_shared(task["worktree_path"],
                          task_links(task) + list(pcfg["worktree_links"] if pcfg else []))
    gitutil.git(pcfg["path"], "worktree", "remove", task["worktree_path"], timeout=300)
    with db.tx() as conn:
        db.update_task(conn, op_id, worktree_path=None, links=None)
        db.log_event(conn, op_id, "info", f"worktree removido: {task['worktree_path']}")


def guard():
    """Confere o diff real das tasks executando contra as areas declaradas."""
    cfg = config.load()
    running = db.query("SELECT * FROM task WHERE state = 'executando' "
                       "AND worktree_path IS NOT NULL AND grupo_de IS NULL")
    for t in running:
        pcfg = config.project(cfg, t["project"])
        if not pcfg or not Path(t["worktree_path"]).exists():
            continue
        files = gitutil.changed_files(t["worktree_path"], pcfg["base"])
        with db.tx() as conn:
            mine = group_areas(conn, t["op_id"])
            others = {r["op_id"]: group_areas(conn, r["op_id"]) for r in conn.execute(
                f"SELECT op_id FROM task WHERE project = ? AND op_id != ? AND grupo_de IS NULL "
                f"AND state IN {db.ACTIVE_STATES}", (t["project"], t["op_id"]))}
            outside = [f for f in files if not areas.covered(f, mine)]
            for f in outside:
                conn.execute("INSERT OR IGNORE INTO area (task_id, path, origem, nota) "
                             "VALUES (?, ?, 'diff', 'alterado fora das areas previstas')",
                             (t["op_id"], f))
            if outside:
                db.log_event(conn, t["op_id"], "alerta",
                             "alterou fora das areas previstas: " + ", ".join(outside[:10]))
            invaded = [(f, oid) for f in files for oid, oa in others.items()
                       if any(areas.overlap(f, a) for a in oa)]
            if invaded:
                f, oid = invaded[0]
                alert = f"invadiu area de #{oid} ({f})"
                if alert != t["alert"]:
                    db.update_task(conn, t["op_id"], alert=alert)
                    db.log_event(conn, t["op_id"], "alerta",
                                 alert + "; dispatch automatico do projeto pausado")
