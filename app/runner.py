"""Execucao de uma task: worktree + Claude Code headless (ou preparo para o terminal).

Um grupo de tasks roda como uma so: o lider da o worktree/branch, o prompt
traz todas as tasks e o agente abre um unico MR.

Dois modos de disparo:
  - agente:   o app roda `claude -p` no worktree e le o stream ate o fim;
  - terminal: o app so move o card e cria o worktree; voce roda o Claude no
              seu terminal e o merge_watch percebe o MR quando ele aparecer.
"""
import json
import subprocess
import sys
import threading
import uuid
from pathlib import Path

from jinja2 import Template

from . import areas, claude_cli, config, db, gitutil, hosts, op

DATA_DIR = db.DB_PATH.parent
LOG_DIR = DATA_DIR / "logs"
PROMPT_DIR = DATA_DIR / "prompts"

_procs = {}          # op_id -> Popen do agente em execucao neste processo
_lock = threading.Lock()


class RunError(Exception):
    pass


def is_live(op_id):
    with _lock:
        proc = _procs.get(op_id)
    return proc is not None and proc.poll() is None


def worktree_target(task, pcfg, cfg):
    slug = gitutil.slugify(task["subject"])
    branch = cfg["branch_pattern"].format(id=task["op_id"], slug=slug)
    repo = Path(pcfg["path"])
    root = cfg["worktree_root"].format(repo_parent=repo.parent, repo=repo)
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
    return branch, path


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
        status_desenvolvido=cfg["status"]["desenvolvido"])


def start(op_id, kind="agente"):
    """Marca a task como executando (sincrono) e dispara o trabalho em background."""
    cfg = config.load()
    task = db.get_task(op_id)
    if not task:
        raise RunError(f"task #{op_id} nao existe")
    if task["grupo_de"]:
        raise RunError(f"#{op_id} esta no grupo de #{task['grupo_de']}: execute pelo lider")
    if task["state"] not in ("fila", "falhou"):
        raise RunError(f"task #{op_id} esta em '{task['state']}'")
    pcfg = config.project(cfg, task["project"])
    if not pcfg or not pcfg["path"]:
        raise RunError(f"projeto '{task['project']}' sem repo configurado")
    if is_live(op_id):
        raise RunError(f"task #{op_id} ja tem agente rodando")
    with db.tx() as conn:
        db.set_state(conn, op_id, "executando",
                     "agente disparado" if kind == "agente" else "preparada para o terminal",
                     alert=None, last_error=None, block_reason=None)
    threading.Thread(target=_run, args=(op_id, kind), name=f"tm-run-{op_id}",
                     daemon=True).start()


def _fail(op_id, msg):
    with db.tx() as conn:
        db.set_state(conn, op_id, "falhou", msg, last_error=msg)


def move_op(op_id, status):
    """Move o card da task (e dos membros do grupo dela) no OpenProject."""
    with db.tx() as conn:
        ids = db.group_ids(conn, op_id)
    for tid in ids:
        try:
            prev, assignee = op.move(tid, status)
            with db.tx() as conn:
                db.update_task(conn, tid, op_status=status, assignee=assignee)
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


def _run(op_id, kind):
    try:
        _run_steps(op_id, kind)
    except Exception as exc:  # noqa: BLE001 - task nao pode ficar presa em 'executando'
        _fail(op_id, f"erro inesperado: {exc!r}")


def _run_steps(op_id, kind):
    cfg = config.load()
    task = db.get_task(op_id)
    pcfg = config.project(cfg, task["project"])
    move_op(op_id, cfg["status"]["em_andamento"])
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
        with db.tx() as conn:
            conn.execute("INSERT INTO run (task_id, kind, started_at, result) VALUES (?, ?, ?, ?)",
                         (op_id, "terminal", db.now(), terminal_command(wt, prompt_file)))
            db.log_event(conn, op_id, "info", f"worktree pronto em {wt}")
        return
    _run_agent(op_id, pcfg, wt, prompt)


def terminal_command(wt, prompt_file):
    return f'cd "{wt}"; claude (Get-Content -Raw -Encoding utf8 "{prompt_file}")'


def _run_agent(op_id, pcfg, wt, prompt):
    session_id = str(uuid.uuid4())
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with db.tx() as conn:
        cur = conn.execute("INSERT INTO run (task_id, kind, started_at, session_id) "
                           "VALUES (?, 'agente', ?, ?)", (op_id, db.now(), session_id))
        run_id = cur.lastrowid
        log_path = LOG_DIR / f"{op_id}-{run_id}.jsonl"
        conn.execute("UPDATE run SET log_path = ? WHERE id = ?", (str(log_path), run_id))

    cmd = [claude_cli.binary(), "-p", "--output-format", "stream-json", "--verbose",
           "--session-id", session_id, "--permission-mode", pcfg["permission_mode"],
           "--allowedTools", ",".join(pcfg["allowed_tools"])]
    try:
        proc = subprocess.Popen(cmd, cwd=wt, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                errors="replace", creationflags=gitutil.NO_WINDOW)
    except OSError as exc:
        _fail(op_id, f"nao consegui iniciar o claude: {exc}")
        return
    with _lock:
        _procs[op_id] = proc
    with db.tx() as conn:
        conn.execute("UPDATE run SET pid = ? WHERE id = ?", (proc.pid, run_id))
    proc.stdin.write(prompt)
    proc.stdin.close()

    result_event, texts = None, []
    with open(log_path, "w", encoding="utf-8") as fh:
        for line in proc.stdout:
            fh.write(line)
            fh.flush()
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") == "result":
                result_event = ev
            for block in (ev.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "text":
                    texts.append(block["text"])
    code = proc.wait()
    with _lock:
        _procs.pop(op_id, None)
    _finish(op_id, run_id, code, result_event, "\n".join(texts))


def _finish(op_id, run_id, code, result_event, transcript):
    cfg = config.load()
    result_event = result_event or {}
    final_text = result_event.get("result") or transcript
    data = claude_cli.extract_json(final_text) or {}
    mr_url = data.get("mr_url") or claude_cli.find_mr_url(final_text) \
        or claude_cli.find_mr_url(transcript)
    ok = code == 0 and not result_event.get("is_error") and (
        data.get("status") == "ok" or (not data and mr_url))
    with db.tx() as conn:
        conn.execute("UPDATE run SET finished_at = ?, exit_code = ?, cost_usd = ?, result = ? "
                     "WHERE id = ?", (db.now(), code, result_event.get("total_cost_usd"),
                                      json.dumps(data, ensure_ascii=False) if data else None,
                                      run_id))
        task = db.get_task(op_id)
        if task["state"] != "executando":   # cancelada no meio do caminho
            return
        if ok:
            db.set_state(conn, op_id, "mr_aberto", data.get("resumo") or "agente concluiu",
                         mr_url=mr_url)
        else:
            reason = data.get("resumo") or result_event.get("subtype") or f"exit {code}"
            db.set_state(conn, op_id, "falhou", f"agente nao concluiu: {reason}",
                         last_error=reason, mr_url=mr_url)
    if ok:
        move_op(op_id, cfg["status"]["desenvolvido"])


def cancel(op_id):
    with _lock:
        proc = _procs.pop(op_id, None)
    if proc and proc.poll() is None:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, creationflags=gitutil.NO_WINDOW)
        else:
            proc.kill()
    with db.tx() as conn:
        db.set_state(conn, op_id, "falhou", "cancelada pelo usuario", last_error="cancelada")


def remove_worktree(op_id):
    task = db.get_task(op_id)
    pcfg = config.project(config.load(), task["project"])
    if not task["worktree_path"]:
        return
    gitutil.git(pcfg["path"], "worktree", "remove", task["worktree_path"], timeout=300)
    with db.tx() as conn:
        db.update_task(conn, op_id, worktree_path=None)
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
