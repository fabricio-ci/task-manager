"""Task Manager: painel local para enfileirar tasks do OpenProject e acompanhar os agentes."""
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import areas, config, db, gitutil, op, op_sync, runner, scheduler

APP_DIR = Path(__file__).resolve().parent


@asynccontextmanager
async def lifespan(_app):
    db.init()
    scheduler.start_loops()
    yield
    scheduler.stop_loops()


app = FastAPI(title="Task Manager", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
templates = Jinja2Templates(directory=APP_DIR / "templates")

COLUMNS = [
    ("backlog", "Backlog"),
    ("fila", "Fila"),
    ("executando", "Executando"),
    ("mr_aberto", "MR aberto"),
    ("falhou", "Falhou"),
    ("mergeada", "Mergeada"),
]


def back(request, fallback="/"):
    return RedirectResponse(request.headers.get("referer") or fallback, status_code=303)


def flash(conn, task_id, msg, kind="info"):
    db.log_event(conn, task_id, kind, msg)


def op_link(op_id):
    try:
        return op.url(op_id)
    except op.OpError:
        return None


templates.env.globals["op_link"] = op_link


# --- quadro ----------------------------------------------------------------

def board_context():
    cfg = config.load()
    tasks = db.query("SELECT * FROM task WHERE state != 'fechada' ORDER BY queue_pos")
    area_rows = db.query("SELECT task_id, path, origem FROM area ORDER BY path")
    by_task = {}
    for a in area_rows:
        by_task.setdefault(a["task_id"], []).append(a)
    cols = {key: [] for key, _ in COLUMNS}
    members = {}
    for t in tasks:
        t["areas"] = by_task.get(t["op_id"], [])
        t["modo"] = scheduler.effective_mode(t, cfg)
        if t["grupo_de"]:
            members.setdefault(t["grupo_de"], []).append(t)
    for t in tasks:
        if t["grupo_de"]:
            continue    # aparece dentro do card do lider
        t["membros"] = sorted(members.get(t["op_id"], []), key=lambda m: m["op_id"])
        for m in t["membros"]:
            t["areas"] += [a for a in m["areas"] if a["path"] not in
                           {x["path"] for x in t["areas"]}]
        cols[t["state"]].append(t)
    cols["mergeada"] = sorted(cols["mergeada"], key=lambda t: t["merged_at"] or "",
                              reverse=True)[:15]
    running = sum(1 for t in tasks if t["state"] == "executando" and not t["grupo_de"])
    events = db.query("SELECT * FROM event ORDER BY id DESC LIMIT 12")
    return {"columns": COLUMNS, "cols": cols, "cfg": cfg, "running": running,
            "events": events, "unmapped": not cfg["projetos"]}


@app.get("/", response_class=HTMLResponse)
def board(request: Request):
    return templates.TemplateResponse(request, "board.html", board_context())


@app.get("/partials/board", response_class=HTMLResponse)
def board_partial(request: Request):
    return templates.TemplateResponse(request, "_board.html", board_context())


@app.post("/sync")
def sync(request: Request):
    try:
        op_sync.sync()
    except op.OpError as exc:
        with db.tx() as conn:
            flash(conn, None, f"sync falhou: {exc}", "erro")
    scheduler.kick("dispatch")
    return back(request)


@app.post("/modo")
def set_global_mode(request: Request, modo: str = Form(...)):
    cfg = config.load()
    cfg["modo_padrao"] = "auto" if modo == "auto" else "manual"
    config.save(cfg)
    with db.tx() as conn:
        flash(conn, None, f"modo padrao: {cfg['modo_padrao']}")
    scheduler.kick("dispatch")
    return back(request)


@app.post("/fila/ordem")
def reorder(ids: str = Form(...)):
    with db.tx() as conn:
        for pos, op_id in enumerate(i for i in ids.split(",") if i):
            conn.execute("UPDATE task SET queue_pos = ? WHERE op_id = ?", (pos + 1, int(op_id)))
    scheduler.evaluate()
    scheduler.kick("dispatch")
    return {"ok": True}


# --- acoes de task ---------------------------------------------------------
# Acoes de fila/execucao de um membro de grupo valem para o grupo: vao para o lider.

@app.post("/task/{op_id}/fila")
def to_queue(request: Request, op_id: int):
    op_id = db.lead_of(op_id)
    ranks = scheduler.priority_ranks()      # fora da transacao: pode chamar o OP
    with db.tx() as conn:
        db.set_state(conn, op_id, "fila", queue_pos=scheduler.queue_pos_for(conn, op_id, ranks))
    scheduler.evaluate()
    scheduler.kick("areas")
    scheduler.kick("dispatch")
    return back(request)


@app.post("/task/{op_id}/backlog")
def to_backlog(request: Request, op_id: int):
    task = db.get_task(db.lead_of(op_id))
    if task and task["state"] in ("fila", "falhou"):
        with db.tx() as conn:
            db.set_state(conn, task["op_id"], "backlog", block_reason=None)
    return back(request)


@app.post("/task/{op_id}/executar")
def execute(request: Request, op_id: int, kind: str = Form("agente")):
    try:
        runner.start(db.lead_of(op_id), "terminal" if kind == "terminal" else "agente")
    except runner.RunError as exc:
        with db.tx() as conn:
            flash(conn, op_id, str(exc), "erro")
    return back(request)


@app.post("/task/{op_id}/cancelar")
def cancel(request: Request, op_id: int):
    runner.cancel(db.lead_of(op_id))
    return back(request)


@app.post("/task/{op_id}/retentar")
def retry(request: Request, op_id: int):
    op_id = db.lead_of(op_id)
    with db.tx() as conn:
        db.set_state(conn, op_id, "fila", "devolvida para a fila", last_error=None, alert=None)
    scheduler.evaluate()
    return back(request)


@app.post("/task/{op_id}/mr-aberto")
def mark_mr(request: Request, op_id: int, mr_url: str = Form("")):
    """Para quando o MR foi aberto por fora e o watcher ainda nao percebeu."""
    op_id = db.lead_of(op_id)
    with db.tx() as conn:
        db.set_state(conn, op_id, "mr_aberto", "marcado manualmente",
                     mr_url=mr_url.strip() or None)
    return back(request)


@app.post("/task/{op_id}/modo")
def set_task_mode(request: Request, op_id: int, modo: str = Form("")):
    op_id = db.lead_of(op_id)
    with db.tx() as conn:
        db.update_task(conn, op_id, dispatch_mode=modo if modo in ("auto", "manual") else None)
    scheduler.kick("dispatch")
    return back(request)


@app.post("/task/{op_id}/alerta/limpar")
def clear_alert(request: Request, op_id: int):
    op_id = db.lead_of(op_id)
    with db.tx() as conn:
        db.update_task(conn, op_id, alert=None)
        flash(conn, op_id, "alerta reconhecido")
    scheduler.kick("dispatch")
    return back(request)


@app.post("/task/{op_id}/worktree/remover")
def remove_worktree(request: Request, op_id: int):
    op_id = db.lead_of(op_id)
    try:
        runner.remove_worktree(op_id)
    except gitutil.GitError as exc:
        with db.tx() as conn:
            flash(conn, op_id, f"nao removi o worktree: {exc}", "erro")
    return back(request)


@app.post("/grupo")
def group_selected(request: Request, ids: str = Form(...)):
    """Agrupa as tasks marcadas no quadro. Lider: a primeira da fila (senao, a primeira)."""
    chosen = [int(i) for i in ids.split(",") if i.strip().isdigit()]
    tasks = [t for t in (db.get_task(i) for i in chosen) if t]
    if len(tasks) < 2:
        return back(request)
    tasks.sort(key=lambda t: (t["state"] != "fila", t["queue_pos"], t["op_id"]))
    lead_id = tasks[0]["grupo_de"] or tasks[0]["op_id"]
    try:
        with db.tx() as conn:
            for t in tasks[1:]:
                if (t["grupo_de"] or t["op_id"]) != lead_id:
                    db.join_group(conn, t["op_id"], lead_id)
    except db.GroupError as exc:
        with db.tx() as conn:
            flash(conn, None, f"nao agrupei: {exc}", "erro")
    scheduler.evaluate()
    scheduler.kick("areas")
    scheduler.kick("dispatch")
    return back(request)


@app.post("/task/{op_id}/grupo")
def join_group(request: Request, op_id: int, com: int = Form(...)):
    """Agrupa a task com a #`com`: implementadas juntas, no mesmo branch e MR."""
    try:
        with db.tx() as conn:
            db.join_group(conn, op_id, com)
    except db.GroupError as exc:
        with db.tx() as conn:
            flash(conn, op_id, f"nao agrupei: {exc}", "erro")
    scheduler.evaluate()
    scheduler.kick("areas")
    scheduler.kick("dispatch")
    return back(request)


@app.post("/task/{op_id}/grupo/sair")
def leave_group(request: Request, op_id: int):
    """Membro: sai do grupo. Lider: desfaz o grupo inteiro."""
    try:
        with db.tx() as conn:
            db.leave_group(conn, op_id)
    except db.GroupError as exc:
        with db.tx() as conn:
            flash(conn, op_id, f"nao desfiz o grupo: {exc}", "erro")
    scheduler.evaluate()
    scheduler.kick("dispatch")
    return back(request)


@app.post("/task/{op_id}/areas")
def add_area(request: Request, op_id: int, path: str = Form(...)):
    with db.tx() as conn:
        for raw in path.replace(",", "\n").splitlines():
            if raw.strip():
                conn.execute("INSERT OR REPLACE INTO area (task_id, path, origem) "
                             "VALUES (?, ?, 'manual')", (op_id, areas.normalize(raw)))
        db.update_task(conn, op_id, areas_status="ok")
    scheduler.evaluate()
    scheduler.kick("dispatch")
    return back(request)


@app.post("/task/{op_id}/areas/{area_id}/remover")
def remove_area(request: Request, op_id: int, area_id: int):
    with db.tx() as conn:
        conn.execute("DELETE FROM area WHERE id = ? AND task_id = ?", (area_id, op_id))
    scheduler.evaluate()
    return back(request)


@app.post("/task/{op_id}/areas/estimar")
def reestimate(request: Request, op_id: int):
    with db.tx() as conn:
        db.update_task(conn, op_id, areas_status="pendente")
    scheduler.kick("areas")
    return back(request)


@app.post("/task/{op_id}/deps")
def add_dep(request: Request, op_id: int, depende_de: int = Form(...)):
    try:
        op.add_dependency(op_id, depende_de)
        op_sync.refresh_dependencies(op_id)
        msg, kind = f"dependencia criada no OpenProject: segue #{depende_de}", "info"
    except op.OpError as exc:
        msg, kind = f"nao criei a dependencia: {exc}", "erro"
    with db.tx() as conn:
        flash(conn, op_id, msg, kind)
    scheduler.evaluate()
    return back(request)


@app.post("/task/{op_id}/deps/{depende_de}/remover")
def remove_dep(request: Request, op_id: int, depende_de: int):
    dep = db.one("SELECT * FROM dep WHERE task_id = ? AND depende_de = ?", (op_id, depende_de))
    try:
        if dep and dep["rel_id"]:
            op.remove_relation(dep["rel_id"])
        op_sync.refresh_dependencies(op_id)
        msg, kind = f"dependencia de #{depende_de} removida no OpenProject", "info"
    except op.OpError as exc:
        msg, kind = f"nao removi a dependencia: {exc}", "erro"
    with db.tx() as conn:
        flash(conn, op_id, msg, kind)
    scheduler.evaluate()
    return back(request)


# --- detalhe da task + log -------------------------------------------------

@app.get("/task/{op_id}", response_class=HTMLResponse)
def task_detail(request: Request, op_id: int):
    task = db.get_task(op_id)
    if not task:
        return RedirectResponse("/", status_code=303)
    cfg = config.load()
    lead_id = task["grupo_de"] or op_id
    lead = db.get_task(lead_id)
    ctx = {
        "t": task,
        "cfg": cfg,
        "lead": lead,
        "grupo": db.query("SELECT op_id, subject, assignee FROM task WHERE op_id = ? OR grupo_de = ? "
                          "ORDER BY grupo_de IS NOT NULL, op_id", (lead_id, lead_id)),
        "modo": scheduler.effective_mode(lead, cfg),
        "areas": db.query("SELECT * FROM area WHERE task_id = ? ORDER BY path", (op_id,)),
        "deps": db.query("SELECT d.*, t.state AS dep_state FROM dep d "
                         "LEFT JOIN task t ON t.op_id = d.depende_de WHERE d.task_id = ?",
                         (op_id,)),
        "dependentes": db.query("SELECT d.task_id, t.subject, t.state FROM dep d "
                                "JOIN task t ON t.op_id = d.task_id WHERE d.depende_de = ?",
                                (op_id,)),
        "runs": db.query("SELECT * FROM run WHERE task_id = ? ORDER BY id DESC", (lead_id,)),
        "events": db.query("SELECT * FROM event WHERE task_id = ? ORDER BY id DESC LIMIT 60",
                           (op_id,)),
        "live": runner.is_live(lead_id),
    }
    ctx["last_run"] = ctx["runs"][0] if ctx["runs"] else None
    return templates.TemplateResponse(request, "task.html", ctx)


def _short(value, size=140):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(text.split())
    return text if len(text) <= size else text[:size] + "..."


def format_event(ev):
    """Uma linha legivel por evento do stream-json do Claude (None = omitir)."""
    kind = ev.get("type")
    if kind == "system" and ev.get("subtype") == "init":
        return f"sessao iniciada ({ev.get('model', '?')})"
    if kind == "assistant":
        out = []
        for block in ev.get("message", {}).get("content", []):
            if block.get("type") == "text" and block["text"].strip():
                out.append(block["text"].strip())
            elif block.get("type") == "tool_use":
                inp = block.get("input") or {}
                arg = (inp.get("command") or inp.get("file_path") or inp.get("pattern")
                       or inp.get("description") or inp)
                out.append(f"> {block['name']}: {_short(arg)}")
        return "\n".join(out) or None
    if kind == "user":
        for block in ev.get("message", {}).get("content", []) or []:
            if isinstance(block, dict) and block.get("is_error"):
                return f"! erro na ferramenta: {_short(block.get('content', ''))}"
        return None
    if kind == "result":
        cost = ev.get("total_cost_usd")
        return (f"== fim: {ev.get('subtype')} | {ev.get('num_turns', '?')} turnos"
                + (f" | US$ {cost:.2f}" if cost is not None else ""))
    return None


@app.get("/task/{op_id}/log/stream")
def log_stream(request: Request, op_id: int):
    op_id = db.lead_of(op_id)
    run = db.one("SELECT * FROM run WHERE task_id = ? AND kind = 'agente' "
                 "ORDER BY id DESC LIMIT 1", (op_id,))
    start = int(request.headers.get("last-event-id") or 0)

    def gen():
        if not run or not run["log_path"]:
            yield "event: fim\ndata: sem execucao do agente\n\n"
            return
        path = Path(run["log_path"])
        n = 0
        for _ in range(30):
            if path.exists():
                break
            time.sleep(1)
        else:
            yield "event: fim\ndata: log nao encontrado\n\n"
            return
        with open(path, encoding="utf-8", errors="replace") as fh:
            idle = 0
            while True:
                line = fh.readline()
                if not line:
                    if not runner.is_live(op_id):
                        idle += 1
                        if idle > 2:
                            yield "event: fim\ndata: fim\n\n"
                            return
                    yield ": ping\n\n"
                    time.sleep(1)
                    continue
                idle = 0
                n += 1
                if n <= start:
                    continue
                try:
                    text = format_event(json.loads(line))
                except ValueError:
                    text = line.strip()
                if text:
                    data = "\n".join(f"data: {l}" for l in text.splitlines())
                    yield f"id: {n}\n{data}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache"})


# --- configuracao ----------------------------------------------------------

@app.get("/config", response_class=HTMLResponse)
def config_page(request: Request):
    cfg = config.load()
    try:
        op_projects, op_error = op.list_projects(), None
    except op.OpError as exc:
        op_projects, op_error = [], str(exc)
    projetos = {k: config.project(cfg, k) for k in cfg["projetos"]}
    return templates.TemplateResponse(request, "config.html", {
        "cfg": cfg, "projetos": projetos, "op_projects": op_projects, "op_error": op_error,
        "unmapped": [p for p in op_projects if p["identifier"] not in projetos],
        "events": db.query("SELECT * FROM event WHERE task_id IS NULL ORDER BY id DESC LIMIT 8"),
    })


@app.post("/config")
def save_global(request: Request, max_paralelo: int = Form(...), modo_padrao: str = Form(...),
                poll_op_min: int = Form(...), poll_merge_min: int = Form(...),
                worktree_root: str = Form(...), branch_pattern: str = Form(...),
                em_andamento: str = Form(...), desenvolvido: str = Form(...),
                liberam_dependentes: str = Form(""), gitlab_url: str = Form(""),
                gitlab_token_env: str = Form("GITLAB_TOKEN")):
    cfg = config.load()
    cfg.update(max_paralelo=max(1, max_paralelo), modo_padrao=modo_padrao,
               poll_op_min=max(1, poll_op_min), poll_merge_min=max(1, poll_merge_min),
               worktree_root=worktree_root.strip(), branch_pattern=branch_pattern.strip())
    cfg["status"].update(em_andamento=em_andamento.strip(), desenvolvido=desenvolvido.strip(),
                         liberam_dependentes=[s.strip() for s in liberam_dependentes.split(",")
                                              if s.strip()])
    cfg["hosts"].setdefault("gitlab", {}).update(url=gitlab_url.strip(),
                                                 token_env=gitlab_token_env.strip())
    config.save(cfg)
    return back(request, "/config")


@app.post("/config/projeto")
def save_project(request: Request, key: str = Form(...), path: str = Form(...),
                 base: str = Form(""), host: str = Form(""), remote_project: str = Form(""),
                 mr_via: str = Form(""), prompt: str = Form(""),
                 permission_mode: str = Form("acceptEdits"), allowed_tools: str = Form(""),
                 detectar: str = Form("")):
    cfg = config.load()
    path = path.strip().replace("\\", "/")
    entry = {"path": path}
    if detectar and gitutil.is_repo(path):
        entry.update(gitutil.detect(path, cfg["hosts"]))
    else:
        entry.update(base=base.strip() or "main", host=host or "plain",
                     remote_project=remote_project.strip(), mr_via=mr_via, prompt=prompt.strip(),
                     permission_mode=permission_mode,
                     allowed_tools=[s.strip() for s in allowed_tools.split(",") if s.strip()]
                     or config.PROJECT_DEFAULTS["allowed_tools"])
    cfg["projetos"][key.strip()] = {**cfg["projetos"].get(key.strip(), {}), **entry}
    config.save(cfg)
    with db.tx() as conn:
        flash(conn, None, f"projeto '{key}' salvo")
    return back(request, "/config")


@app.post("/config/projeto/{key}/remover")
def remove_project(request: Request, key: str):
    cfg = config.load()
    cfg["projetos"].pop(key, None)
    config.save(cfg)
    return back(request, "/config")


@app.post("/config/descobrir")
def discover(request: Request, raiz: str = Form(...)):
    """Casa projetos do OpenProject com pastas git de mesmo nome sob `raiz`."""
    cfg = config.load()
    root = Path(raiz.strip())
    try:
        identifiers = {p["identifier"] for p in op.list_projects()}
    except op.OpError as exc:
        with db.tx() as conn:
            flash(conn, None, f"descoberta falhou: {exc}", "erro")
        return back(request, "/config")
    found = []
    for ident in sorted(identifiers - set(cfg["projetos"])):
        candidate = root / ident
        if gitutil.is_repo(candidate):
            cfg["projetos"][ident] = gitutil.detect(candidate, cfg["hosts"])
            found.append(ident)
    config.save(cfg)
    with db.tx() as conn:
        flash(conn, None, f"descobertos em {root}: {', '.join(found) or 'nenhum projeto novo'}")
    return back(request, "/config")
