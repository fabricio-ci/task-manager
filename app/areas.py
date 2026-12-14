"""Areas de codigo de uma task: estimativa pelo Claude e deteccao de overlap.

Uma area e um caminho relativo a raiz do repo: pasta (`auth/`), arquivo
(`front/src/App.tsx`) ou `*` (o repo inteiro). Duas areas conflitam quando
uma contem a outra, comparando por segmento (`auth` nao conflita com `auth2`).
"""
import json
import re
import subprocess

from . import claude_cli, db, gitutil, users

WHOLE_REPO = "*"


def normalize(path):
    path = path.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    path = path.lstrip("/")
    if path in ("", "*", "/"):
        return WHOLE_REPO
    return path


def _segments(path):
    return [s for s in normalize(path).split("/") if s]


def is_external(path):
    """Caminho absoluto fora do repo (ex.: o vault de decisoes que o agente atualiza).

    Fica registrado na task, mas nao e area de codigo: nao tem branch nem MR, entao nao
    entra na deteccao de conflito."""
    return bool(re.match(r"^[A-Za-z]:[\\/]|^\\\\|^~", path.strip()))


def overlap(a, b):
    if is_external(a) or is_external(b):
        return False
    if normalize(a) == WHOLE_REPO or normalize(b) == WHOLE_REPO:
        return True
    sa, sb = _segments(a), _segments(b)
    n = min(len(sa), len(sb))
    return sa[:n] == sb[:n]


def conflicts(areas_a, areas_b):
    """Pares (a, b) que se sobrepoem."""
    return [(a, b) for a in areas_a for b in areas_b if overlap(a, b)]


def covered(path, areas):
    return any(overlap(path, a) and len(_segments(a)) <= len(_segments(path))
               or normalize(a) == WHOLE_REPO for a in areas)


SCHEMA = {
    "type": "object",
    "properties": {
        "areas": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "motivo": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    "required": ["areas"],
}

PROMPT = """Estime quais areas do codigo DESTE repositorio serao alteradas para implementar a task abaixo.
Nao altere nada: apenas leia (Read, Grep, Glob) o suficiente para localizar o codigo envolvido.

Regras para a resposta:
- caminhos relativos a raiz do repo, com `/`;
- prefira pastas terminando em `/`, no nivel mais especifico que ainda cubra a mudanca;
  use arquivo quando a mudanca for pontual;
- inclua o que provavelmente sera tocado junto (testes, migracoes, configs, docs do modulo);
- use `*` somente se a task realmente atravessa o repo inteiro;
- em `motivo`, uma frase curta dizendo por que.

Task #{id}: {subject}

{description}
"""


def estimate(task, pcfg, timeout=900, usage=None):
    """Roda o Claude somente-leitura no repo e devolve [(path, motivo)].
    `usage` (dict), se passado, recebe o custo da execucao em `cost_usd`."""
    prompt = PROMPT.format(id=task["op_id"], subject=task["subject"],
                           description=task.get("description") or "(sem descricao)")
    cmd = [claude_cli.binary(), "-p", "--output-format", "json",
           "--json-schema", json.dumps(SCHEMA),
           "--allowedTools", "Read,Grep,Glob",
           "--disallowedTools", "Edit,Write,Bash,NotebookEdit",
           *claude_cli.model_args("areas")]
    proc = subprocess.run(cmd, cwd=pcfg["path"], input=prompt, capture_output=True,
                          text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, creationflags=gitutil.NO_WINDOW,
                          env=users.subprocess_env())
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip()[-800:])
    event = json.loads(proc.stdout)
    if usage is not None and isinstance(event, dict):
        usage["cost_usd"] = event.get("total_cost_usd")
    data = claude_cli.structured(event) or {}
    out = []
    for item in data.get("areas", []):
        path = normalize(item.get("path", ""))
        if path and path not in (p for p, _ in out):
            out.append((path, item.get("motivo", "")))
    if not out:
        raise RuntimeError("o Claude nao devolveu nenhuma area")
    return out


def estimate_and_store(op_id, pcfg):
    task = db.get_task(op_id)
    with db.tx() as conn:
        db.update_task(conn, op_id, areas_status="estimando")
    usage, started = {}, db.now()

    def record_cost(conn):          # entra na tela de Custos, como as outras execucoes
        if usage.get("cost_usd") is not None:
            conn.execute("INSERT INTO run (task_id, kind, started_at, finished_at, cost_usd, "
                         "user_id) VALUES (?, 'areas', ?, ?, ?, ?)",
                         (op_id, started, db.now(), usage["cost_usd"],
                          (users.current() or {}).get("op_user_id")))

    try:
        found = estimate(task, pcfg, usage=usage)
    except Exception as exc:  # noqa: BLE001 - qualquer falha vira erro visivel na task
        with db.tx() as conn:
            record_cost(conn)
            db.update_task(conn, op_id, areas_status="erro")
            db.log_event(conn, op_id, "erro", f"estimativa de areas falhou: {exc}")
        return
    with db.tx() as conn:
        record_cost(conn)
        conn.execute("DELETE FROM area WHERE task_id = ? AND origem = 'claude'", (op_id,))
        for path, motivo in found:
            conn.execute("INSERT OR IGNORE INTO area (task_id, path, origem, nota) "
                         "VALUES (?, ?, 'claude', ?)", (op_id, path, motivo))
        db.update_task(conn, op_id, areas_status="ok")
        db.log_event(conn, op_id, "info",
                     "areas estimadas: " + ", ".join(p for p, _ in found))
