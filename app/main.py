"""Task Manager: painel local para enfileirar tasks do OpenProject e acompanhar os agentes."""
import json
import re
import subprocess
import time
import os
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import FastAPI, Form, Request
from fastapi.responses import (HTMLResponse, PlainTextResponse, RedirectResponse,
                               StreamingResponse)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from starlette.middleware.sessions import SessionMiddleware

from . import (actions, areas, auth, cofre, config, console, costs, db, gitutil, merge_watch, op,
               op_sync, runner, scheduler, tokens, users)

APP_DIR = Path(__file__).resolve().parent


@asynccontextmanager
async def lifespan(_app):
    db.init()
    runner.recover_interrupted()
    scheduler.start_loops()
    yield
    scheduler.stop_loops()


app = FastAPI(title="Task Manager", lifespan=lifespan)


@app.middleware("http")
async def same_origin_only(request: Request, call_next):
    """Recusa POST vindo de outro site: a configuracao guarda comandos que rodam nesta
    maquina (check_cmd, prompt, permissoes do agente), e o app nao tem login."""
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        source = request.headers.get("origin") or request.headers.get("referer")
        if source and urlparse(source).netloc != request.headers.get("host"):
            return PlainTextResponse("origem nao permitida", status_code=403)
    return await call_next(request)


# --- login e permissoes ------------------------------------------------------
# Login pelo OpenProject (app/auth.py). Toda rota fora de PUBLIC_PATHS exige sessao; a
# requisicao roda "agindo como" o usuario logado (app/users.py), entao o que ela faz no
# OpenProject e no git sai no nome dele.

PUBLIC_PATHS = ("/login", "/auth/callback", "/static/")
ADMIN_PATHS = ("/config", "/usuarios", "/modo", "/sync")
# acoes sobre uma execucao ja disparada: so o dono dela (ou admin)
OWNER_ACTIONS = ("cancelar", "agente", "responder", "retentar", "worktree/remover", "mr-aberto")
TASK_PATH = re.compile(r"^/task/(\d+)(?:/(.*))?$")
CHAT_PATH = re.compile(r"^/console/(\d+)(?:/.*)?$")


def chat_mine(user, chat):
    """Conversa do console e de quem a criou; as de antes do login ficam com os admins."""
    return chat["user_id"] == user["op_user_id"] or (chat["user_id"] is None and user["admin"])


def task_denied(user, op_id, action=""):
    """Motivo de o usuario nao poder ver/agir na task, ou None."""
    task = db.get_task(op_id)
    if not task:
        return None
    lead_id = task["grupo_de"] or op_id
    group = db.query("SELECT * FROM task WHERE op_id = ? OR grupo_de = ?", (lead_id, lead_id))
    if lead_id not in db.visible_ids(user, group):
        return "task de outro usuario"
    lead = next((t for t in group if t["op_id"] == lead_id), task)
    if action.startswith(OWNER_ACTIONS) and not user["admin"] \
            and lead["owner_id"] not in (None, user["op_user_id"]):
        owner = users.get(lead["owner_id"])
        return ("so quem disparou a execucao pode fazer isso"
                + (f" ({owner['nome'] or owner['login']})" if owner else ""))
    return None


@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    if path.startswith(PUBLIC_PATHS):
        return await call_next(request)
    user = auth.session_user(request)
    if not user:
        if request.method == "GET" and not path.startswith("/partials") \
                and not path.endswith("/stream"):
            return RedirectResponse(f"/login?next={quote(path)}", status_code=303)
        return PlainTextResponse("sessao expirada: entre de novo", status_code=401)
    if path.startswith(ADMIN_PATHS) and not user["admin"]:
        return PlainTextResponse("so administradores", status_code=403)
    m = TASK_PATH.match(path)
    if m:
        denied = task_denied(user, int(m.group(1)), m.group(2) or "")
        if denied:
            return PlainTextResponse(denied, status_code=403)
    m = CHAT_PATH.match(path)
    if m:
        chat = console.get(int(m.group(1)))
        if chat and not chat_mine(user, chat):
            return PlainTextResponse("conversa de outro usuario", status_code=403)
    request.state.user = user
    with users.acting_as(user):
        return await call_next(request)


# por ultimo = mais externo: a sessao precisa existir antes do require_login
app.add_middleware(SessionMiddleware, secret_key=cofre.secret_key(), session_cookie="tm_sessao",
                   same_site="lax", max_age=14 * 24 * 3600,
                   https_only=os.environ.get("TM_COOKIE_SEGURO", "").lower() in ("1", "true"))


def user_of(request):
    return getattr(request.state, "user", None)


app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
templates = Jinja2Templates(directory=APP_DIR / "templates")


def static_url(name):
    """URL de /static com a data do arquivo: o navegador nao segura versao antiga em cache."""
    path = APP_DIR / "static" / name
    version = int(path.stat().st_mtime) if path.exists() else 0
    return f"/static/{name}?v={version}"


templates.env.globals["static"] = static_url
templates.env.globals["server_mode"] = config.server_mode

COLUMNS = [
    ("backlog", "Backlog"),
    ("fila", "Fila"),
    ("executando", "Executando"),
    ("aguardando", "Aguardando você"),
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


def idade(iso):
    """'ha 5 min' / 'ha 2 h' / 'ha 3 d' a partir de um horario ISO local."""
    try:
        minutes = int((datetime.now() - datetime.fromisoformat(iso)).total_seconds() // 60)
    except (TypeError, ValueError):
        return ""
    if minutes < 60:
        return f"há {max(0, minutes)} min"
    return f"há {minutes // 60} h" if minutes < 2880 else f"há {minutes // 1440} d"


templates.env.filters["idade"] = idade
templates.env.globals["op_link"] = op_link
templates.env.globals["area_external"] = areas.is_external


# --- login, perfil e usuarios ----------------------------------------------

def login_page(request, erro=None, status=200):
    return templates.TemplateResponse(request, "login.html", {
        "erro": erro, "configurado": auth.configured(),
        "next": request.query_params.get("next") or "/"}, status_code=status)


@app.get("/login", response_class=HTMLResponse)
def login(request: Request):
    if auth.session_user(request):
        return RedirectResponse("/", status_code=303)
    return login_page(request)


@app.get("/login/openproject")
def login_openproject(request: Request, next: str = "/"):
    if not auth.configured():
        return login_page(request, "login pelo OpenProject nao configurado", 503)
    try:
        return RedirectResponse(auth.login_url(request, next), status_code=303)
    except op.OpError as exc:
        return login_page(request, f"nao sei o endereco do OpenProject: {exc}", 503)


@app.get("/auth/callback")
def auth_callback(request: Request, code: str = "", state: str = "", error: str = "",
                  error_description: str = ""):
    if error:
        return login_page(request, f"o OpenProject nao autorizou: {error_description or error}",
                          400)
    try:
        dest = auth.finish_login(request, code, state)
    except auth.AuthError as exc:
        return login_page(request, str(exc), 400)
    return RedirectResponse(dest, status_code=303)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


def profile_context(user, msgs=None):
    cfg = config.load()
    try:
        op_url = auth.op_url()
    except op.OpError:
        op_url = ""
    return {"u": user, "msgs": msgs or [], "falta": users.missing(user),
            "claude": users.masked(user, "claude_token"), "git": users.masked(user, "git_token"),
            "op_url": op_url, "gitlab_url": (cfg["hosts"].get("gitlab") or {}).get("url") or ""}


@app.get("/perfil", response_class=HTMLResponse)
def profile(request: Request):
    return templates.TemplateResponse(request, "perfil.html", profile_context(user_of(request)))


@app.post("/perfil", response_class=HTMLResponse)
def save_profile(request: Request, claude_token: str = Form(""), remover_claude: str = Form(""),
                 git_host: str = Form("gitlab"), git_token: str = Form(""),
                 remover_git: str = Form(""), git_nome: str = Form(""), git_email: str = Form("")):
    """Campo de token vazio mantem o que ja esta salvo; cada token novo e validado antes."""
    user = user_of(request)
    uid = user["op_user_id"]
    git_host = "github" if git_host == "github" else "gitlab"
    fields = {"git_host": git_host, "git_nome": git_nome.strip(), "git_email": git_email.strip()}
    msgs = []
    if remover_claude:
        fields.update(claude_token=None, claude_token_tipo=None)
        msgs.append(("ok", "credencial do Claude removida"))
    elif claude_token.strip():
        ok, msg = tokens.validate_claude(claude_token.strip())
        msgs.append(("ok" if ok else "erro", f"Claude: {msg}"))
        if ok:
            fields.update(claude_token=claude_token.strip(),
                          claude_token_tipo=tokens.claude_kind(claude_token.strip()))
    if remover_git:
        fields["git_token"] = None
        msgs.append(("ok", "token do Git removido"))
    elif git_token.strip():
        ok, msg = tokens.validate_git(git_host, git_token.strip(),
                                      (config.load()["hosts"].get("gitlab") or {}).get("url"))
        msgs.append(("ok" if ok else "erro", f"Git: {msg}"))
        if ok:
            fields["git_token"] = git_token.strip()
    users.save_profile(uid, **fields)
    msgs = msgs or [("ok", "perfil salvo")]
    return templates.TemplateResponse(request, "perfil.html",
                                      profile_context(users.get(uid), msgs))


@app.get("/usuarios", response_class=HTMLResponse)
def users_page(request: Request):
    rows = users.list_all()
    for u in rows:
        u["falta"] = users.missing(u)
        u["rodando"] = db.one("SELECT COUNT(*) AS n FROM task WHERE owner_id = ? "
                              "AND state = 'executando' AND grupo_de IS NULL",
                              (u["op_user_id"],))["n"]
    return templates.TemplateResponse(request, "usuarios.html", {"usuarios": rows})


# --- quadro ----------------------------------------------------------------

def board_context(user=None):
    """Quadro do usuario: as tasks dele e as sem responsavel (admin ve todas)."""
    cfg = config.load()
    tasks = db.query("SELECT * FROM task WHERE state != 'fechada' ORDER BY queue_pos")
    running_all = sum(1 for t in tasks if t["state"] == "executando" and not t["grupo_de"])
    seen = db.visible_ids(user, tasks)
    tasks = [t for t in tasks if t["op_id"] in seen]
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
        # filtro por dev: responsavel no OP ou quem disparou, do lider e dos membros
        devs = {x for m in (t, *t["membros"]) for x in (m["assignee_id"], m["owner_id"]) if x}
        t["devs"] = " ".join(str(d) for d in sorted(devs))
        cols[t["state"]].append(t)
    cols["mergeada"] = sorted(cols["mergeada"], key=lambda t: t["merged_at"] or "",
                              reverse=True)[:15]
    runs = {r["task_id"]: r for r in db.query(
        "SELECT task_id, kind, started_at FROM run WHERE id IN (SELECT MAX(id) FROM run "
        "WHERE kind IN ('agente', 'terminal', 'correcao') GROUP BY task_id)")}
    for t in cols["executando"]:
        t["run"] = runs.get(t["op_id"])
    spent = {r["task_id"]: r["custo"] for r in db.query(
        "SELECT task_id, SUM(cost_usd) AS custo FROM run WHERE cost_usd IS NOT NULL "
        "GROUP BY task_id")}
    for col in cols.values():
        for t in col:
            t["custo"] = spent.get(t["op_id"])
    for t in cols["aguardando"]:
        t["perguntas"] = db.json_of(t, "perguntas") or {}
    for t in cols["mr_aberto"]:
        t["check"] = db.json_of(t, "verificacao")
        t["conflito"] = db.conflict_of(t)
        t["auto"] = db.json_of(t, "pipe_auto") or {}
        t["revisao"] = db.json_of(t, "revisao")
        t["pipe"] = db.pipeline_of(t)
        t["pipe_error"] = merge_watch.api_errors.get(t["project"])
    running = running_all       # a vaga do max_paralelo e de todos os usuarios
    events = [e for e in db.query("SELECT * FROM event ORDER BY id DESC LIMIT 200")
              if e["task_id"] is None or e["task_id"] in seen][:12]
    # Opcoes do filtro por projeto: os configurados e os que ainda tem task no quadro.
    projetos = sorted(set(cfg["projetos"]) | {t["project"] for t in tasks})
    return {"columns": COLUMNS, "cols": cols, "cfg": cfg, "running": running,
            "events": events, "unmapped": not cfg["projetos"], "projetos": projetos,
            "devs": dev_options(tasks), "me_id": (user or {}).get("op_user_id")}


def dev_options(tasks):
    """[(id, nome)] dos devs com task no quadro: responsaveis no OP e quem disparou."""
    names = {u["op_user_id"]: u["nome"] or u["login"] for u in users.list_all()}
    for t in tasks:
        if t["assignee_id"] and t["assignee"]:
            names.setdefault(t["assignee_id"], t["assignee"])
    ids = {x for t in tasks for x in (t["assignee_id"], t["owner_id"]) if x}
    return sorted(((i, names.get(i) or f"usuário #{i}") for i in ids),
                  key=lambda d: d[1].casefold())


@app.get("/", response_class=HTMLResponse)
def board(request: Request):
    return templates.TemplateResponse(request, "board.html", board_context(user_of(request)))


@app.get("/partials/board", response_class=HTMLResponse)
def board_partial(request: Request):
    return templates.TemplateResponse(request, "_board.html", board_context(user_of(request)))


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
def reorder(request: Request, ids: str = Form(...)):
    """Ordem que o usuario ve; as tasks que ele nao ve mantem a posicao relativa."""
    mine = [int(i) for i in ids.split(",") if i]
    queue = [t["op_id"] for t in db.query("SELECT op_id FROM task WHERE state = 'fila' "
                                          "AND grupo_de IS NULL ORDER BY queue_pos")]
    slots = iter(mine)
    mine_set = set(mine)
    actions.reorder([next(slots, q) if q in mine_set else q for q in queue]
                    + [i for i in mine if i not in queue])
    return {"ok": True}


# --- acoes de task ---------------------------------------------------------
# Acoes de fila/execucao de um membro de grupo valem para o grupo: vao para o lider.

@app.post("/task/{op_id}/fila")
def to_queue(request: Request, op_id: int):
    actions.queue(op_id)
    return back(request)


@app.post("/task/{op_id}/backlog")
def to_backlog(request: Request, op_id: int):
    try:
        actions.backlog(op_id)
    except ValueError:
        pass                # card desatualizado na tela: nada a fazer
    return back(request)


@app.post("/task/{op_id}/executar")
def execute(request: Request, op_id: int, kind: str = Form("agente")):
    try:
        runner.start(db.lead_of(op_id), "terminal" if kind == "terminal" else "agente",
                     user=user_of(request))
    except runner.RunError as exc:
        with db.tx() as conn:
            flash(conn, op_id, str(exc), "erro")
    return back(request)


@app.post("/task/{op_id}/cancelar")
def cancel(request: Request, op_id: int):
    runner.cancel(db.lead_of(op_id))
    return back(request)


@app.post("/task/{op_id}/agente")
def ask_agent(request: Request, op_id: int, texto: str = Form("")):
    """Pedido ao agente que implementou a task (ex.: corrigir o pipeline do MR)."""
    op_id = db.lead_of(op_id)
    pipe = db.pipeline_of(db.get_task(op_id) or {})
    if not texto.strip():       # botao "Corrigir" do card: o pedido e o problema do MR
        task = db.get_task(op_id) or {}
        texto = " ".join(
            ([runner.CONFLICT_FIX] if db.conflict_of(task) else [])
            + ([runner.PIPELINE_FIX] if pipe and pipe.get("status") == "falhou" else []))
    try:
        runner.followup(op_id, texto, user=user_of(request))
    except runner.RunError as exc:
        with db.tx() as conn:
            flash(conn, op_id, str(exc), "erro")
        return back(request)
    return RedirectResponse(f"/task/{op_id}#execucao", status_code=303)


@app.post("/task/{op_id}/responder")
async def answer_agent(request: Request, op_id: int):
    """Resposta do dev as perguntas que o agente deixou; retoma a execucao."""
    op_id = db.lead_of(op_id)
    form = await request.form()
    asked = (db.json_of(db.get_task(op_id) or {}, "perguntas") or {}).get("itens") or []
    lines = []
    for i, q in enumerate(asked):
        reply = str(form.get(f"o{i}") or "").strip() or str(form.get(f"r{i}") or "").strip()
        lines.append(f"{i + 1}. {q['pergunta']}\n   Resposta: "
                     + (reply or "(sem resposta do dev: use a opcao que voce recomendou e "
                                 "diga no resumo qual foi)"))
    extra = str(form.get("texto") or "").strip()
    if extra:
        lines.append(("Observacoes do dev: " if lines else "") + extra)
    try:
        runner.answer(op_id, "\n".join(lines), user=user_of(request))
    except runner.RunError as exc:
        with db.tx() as conn:
            flash(conn, op_id, str(exc), "erro")
        return back(request)
    return RedirectResponse(f"/task/{op_id}#execucao", status_code=303)


@app.post("/task/{op_id}/mr/verificar")
def check_mr(request: Request, op_id: int):
    """Consulta o MR e o pipeline agora, sem esperar o proximo ciclo."""
    merge_watch.check(only=db.lead_of(op_id))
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


@app.post("/task/{op_id}/mergeada")
def mark_merged(request: Request, op_id: int):
    """Para quando o MR foi mergeado e o watcher nao consegue confirmar (squash merge
    com o branch apagado e sem acesso a API, por exemplo)."""
    op_id = db.lead_of(op_id)
    with db.tx() as conn:
        if db.get_task(op_id)["state"] != "mr_aberto":
            flash(conn, op_id, "so uma task em MR aberto pode ser marcada como mergeada", "erro")
            return back(request)
        db.set_state(conn, op_id, "mergeada", "marcada como mergeada manualmente",
                     merged_at=db.now(), alert=None, last_error=None)
    scheduler.evaluate()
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
    if len(chosen) < 2 or any(task_denied(user_of(request), i) for i in chosen):
        return back(request)
    try:
        actions.group(chosen)
    except db.GroupError as exc:
        with db.tx() as conn:
            flash(conn, None, f"nao agrupei: {exc}", "erro")
    return back(request)


@app.post("/task/{op_id}/grupo")
def join_group(request: Request, op_id: int, com: int = Form(...)):
    """Agrupa a task com a #`com`: implementadas juntas, no mesmo branch e MR."""
    if task_denied(user_of(request), com):
        return back(request)
    try:
        actions.join(op_id, com)
    except db.GroupError as exc:
        with db.tx() as conn:
            flash(conn, op_id, f"nao agrupei: {exc}", "erro")
    return back(request)


@app.post("/task/{op_id}/grupo/sair")
def leave_group(request: Request, op_id: int):
    """Membro: sai do grupo. Lider: desfaz o grupo inteiro."""
    try:
        actions.ungroup(op_id)
    except db.GroupError as exc:
        with db.tx() as conn:
            flash(conn, op_id, f"nao desfiz o grupo: {exc}", "erro")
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
        actions.add_dependency(op_id, depende_de)
    except op.OpError as exc:
        with db.tx() as conn:
            flash(conn, op_id, f"nao criei a dependencia: {exc}", "erro")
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
        "pai": db.get_task(task["parent_id"]) if task["parent_id"] else None,
        "filhas": db.query("SELECT op_id, subject, state, op_status, assignee FROM task "
                           "WHERE parent_id = ? ORDER BY state = 'fechada', op_id", (op_id,)),
        "runs": db.query("SELECT * FROM run WHERE task_id = ? AND kind NOT IN ('areas', 'revisao') "
                         "ORDER BY id DESC", (lead_id,)),
        "custo": db.one("SELECT SUM(cost_usd) AS total, COUNT(cost_usd) AS n FROM run "
                        "WHERE task_id = ?", (lead_id,)),
        "events": db.query("SELECT * FROM event WHERE task_id = ? ORDER BY id DESC LIMIT 60",
                           (op_id,)),
        "live": runner.is_live(lead_id),
        "dono": users.get(lead["owner_id"]),
        "pipe": db.pipeline_of(lead),
        "perguntas": db.json_of(lead, "perguntas") or {},
        "check": db.json_of(lead, "verificacao"),
        "conflito": db.conflict_of(lead),
        "conflict_fix": runner.CONFLICT_FIX,
        "revisao": db.json_of(lead, "revisao"),
        "pipe_error": merge_watch.api_errors.get(lead["project"]),
        "pipeline_fix": runner.PIPELINE_FIX,
    }
    ctx["last_run"] = ctx["runs"][0] if ctx["runs"] else None
    return templates.TemplateResponse(request, "task.html", ctx)


def _short(value, size=140):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(text.split())
    return text if len(text) <= size else text[:size] + "..."


def format_event(ev):
    """Uma linha legivel por evento do stream-json do Claude (None = omitir)."""
    if not isinstance(ev, dict):
        return None
    kind = ev.get("type")
    msg = ev.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    content = content if isinstance(content, list) else []
    if kind == "system" and ev.get("subtype") == "init":
        return f"sessao iniciada ({ev.get('model', '?')})"
    if kind == "system" and ev.get("subtype") == "permission_denied":
        return f"! permissao negada ({ev.get('tool_name', '?')}): {_short(msg or '', 300)}"
    if kind == "assistant":
        out = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and block["text"].strip():
                out.append(block["text"].strip())
            elif block.get("type") == "tool_use":
                inp = block.get("input") or {}
                arg = (inp.get("command") or inp.get("file_path") or inp.get("pattern")
                       or inp.get("description") or inp)
                out.append(f"> {block['name']}: {_short(arg)}")
        return "\n".join(out) or None
    if kind == "user":
        for block in content:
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
    run = db.one("SELECT * FROM run WHERE task_id = ? AND kind NOT IN ('areas', 'revisao') "
                 "ORDER BY id DESC LIMIT 1", (op_id,))
    start = int(request.headers.get("last-event-id") or 0)
    terminal = bool(run) and run["kind"] == "terminal"

    def live():
        # no terminal o app nao ve o processo: acompanha enquanto a task estiver executando
        if terminal:
            return (db.get_task(op_id) or {}).get("state") == "executando"
        return runner.is_live(op_id)

    def find_log():
        if terminal:
            return runner.session_log(run, (db.get_task(op_id) or {}).get("worktree_path"))
        return Path(run["log_path"]) if run["log_path"] else None

    def gen():
        if not run:
            yield "event: fim\ndata: sem execucao do agente\n\n"
            return
        n, waited = 0, 0
        while True:
            path = find_log()
            if path and path.exists():
                break
            if terminal and not waited:
                yield "data: aguardando a sessao: rode o comando acima no seu terminal...\n\n"
            waited += 1
            if not live() or (not terminal and waited > 30):
                yield "event: fim\ndata: log nao encontrado\n\n"
                return
            yield ": ping\n\n"
            time.sleep(2 if terminal else 1)
        with open(path, encoding="utf-8", errors="replace") as fh:
            idle = 0
            while True:
                line = fh.readline()
                if not line:
                    if not live():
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


# --- console ---------------------------------------------------------------

def render_chat_text(text):
    """Markdown minimo da resposta: escapa, **negrito**, `codigo` e #id vira link da task."""
    out = str(escape(text or ""))
    out = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", out)
    out = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", out)
    out = re.sub(r"(?<![\w&/])#(\d+)\b", r'<a href="/task/\1">#\1</a>', out)
    return Markup(out)


templates.env.filters["chat"] = render_chat_text
templates.env.globals["describe_acao"] = console.describe


def _my_chats(user):
    return [c for c in db.query("SELECT * FROM chat ORDER BY id DESC LIMIT 200")
            if chat_mine(user, c)][:40]


def console_context(user, chat_id=None):
    cfg = config.load()
    chats = _my_chats(user)
    chat = console.get(chat_id) if chat_id else None
    return {"cfg": cfg, "chats": chats, "chat": chat,
            "msgs": console.messages(chat["id"]) if chat else [],
            "busy": bool(chat) and console.is_busy(chat["id"]),
            "busy_ids": {c["id"] for c in chats if console.is_busy(c["id"])},
            "started": console.turn_started(chat["id"]) if chat else None,
            "projetos": sorted(cfg["projetos"])}


@app.get("/console", response_class=HTMLResponse)
def console_home(request: Request):
    mine = _my_chats(user_of(request))
    if mine:
        return RedirectResponse(f"/console/{mine[0]['id']}", status_code=303)
    return templates.TemplateResponse(request, "console.html", console_context(user_of(request)))


@app.post("/console/nova")
def console_new(request: Request, projeto: str = Form("")):
    chat_id = console.create(projeto.strip() or None, user_of(request)["op_user_id"])
    return RedirectResponse(f"/console/{chat_id}", status_code=303)


@app.get("/console/{chat_id}", response_class=HTMLResponse)
def console_chat(request: Request, chat_id: int):
    ctx = console_context(user_of(request), chat_id)
    if not ctx["chat"]:
        return RedirectResponse("/console", status_code=303)
    return templates.TemplateResponse(request, "console.html", ctx)


@app.post("/console/{chat_id}/msg")
def console_send(chat_id: int, texto: str = Form("")):
    try:
        console.send(chat_id, texto)
    except console.ConsoleError:
        pass                # mensagem vazia ou turno em andamento: a tela ja mostra
    return RedirectResponse(f"/console/{chat_id}", status_code=303)


@app.post("/console/{chat_id}/cancelar")
def console_cancel(chat_id: int):
    console.cancel(chat_id)
    return RedirectResponse(f"/console/{chat_id}", status_code=303)


@app.post("/console/{chat_id}/apagar")
def console_delete(chat_id: int):
    console.delete(chat_id)
    return RedirectResponse("/console", status_code=303)


@app.post("/console/{chat_id}/acao/{msg_id}/{index}")
def console_apply(chat_id: int, msg_id: int, index: int):
    try:
        console.apply(msg_id, index)
    except console.ConsoleError:
        pass
    return RedirectResponse(f"/console/{chat_id}#m{msg_id}", status_code=303)


@app.post("/console/{chat_id}/acao/{msg_id}")
def console_apply_all(chat_id: int, msg_id: int):
    console.apply_all(msg_id)
    return RedirectResponse(f"/console/{chat_id}#m{msg_id}", status_code=303)


@app.get("/console/{chat_id}/stream")
def console_stream(chat_id: int):
    """Progresso do turno em andamento (ferramentas que o agente usa)."""

    def gen():
        path = None
        yield "event: fase\ndata: iniciando o agente\n\n"
        while console.is_busy(chat_id):
            path = console.current_log(chat_id)
            if path and path.exists():
                break
            yield ": ping\n\n"
            time.sleep(0.5)
        if not path or not path.exists():
            yield "event: fim\ndata: fim\n\n"
            return
        with open(path, encoding="utf-8", errors="replace") as fh:
            while True:
                line = fh.readline()
                if not line:
                    if not console.is_busy(chat_id):
                        yield "event: fim\ndata: fim\n\n"
                        return
                    yield ": ping\n\n"
                    time.sleep(0.5)
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                fase, lines = console.progress(ev)
                if fase:
                    yield f"event: fase\ndata: {fase}\n\n"
                for text in lines:
                    yield "".join(f"data: {l}\n" for l in text.splitlines()) + "\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache"})


# --- custos ----------------------------------------------------------------

@app.get("/custos", response_class=HTMLResponse)
def costs_page(request: Request):
    """O dev ve o custo das execucoes dele; o admin ve o de todos, com a quebra por usuario."""
    user = user_of(request)
    runs = db.query("SELECT r.task_id, r.kind, r.started_at, r.cost_usd, r.user_id, t.project, "
                    "t.subject, t.state FROM run r JOIN task t ON t.op_id = r.task_id "
                    "WHERE r.cost_usd IS NOT NULL")
    chats = db.query("SELECT m.at AS started_at, m.cost_usd, c.project, c.user_id FROM chat_msg m "
                     "JOIN chat c ON c.id = m.chat_id WHERE m.cost_usd IS NOT NULL")
    if not user["admin"]:
        runs = [r for r in runs if r["user_id"] == user["op_user_id"]]
        chats = [c for c in chats if c["user_id"] == user["op_user_id"]]
    ctx = costs.summary(runs, chats)
    if user["admin"]:
        names = {u["op_user_id"]: u["nome"] or u["login"] for u in users.list_all()}
        ctx["por_usuario"] = costs.by_user(runs, chats, names)
    return templates.TemplateResponse(request, "custos.html", ctx)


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
                max_paralelo_usuario: int = Form(config.DEFAULTS["max_paralelo_usuario"]),
                poll_op_min: int = Form(...), poll_merge_min: int = Form(...),
                worktree_root: str = Form(...), branch_pattern: str = Form(...),
                em_andamento: str = Form(...), desenvolvido: str = Form(...),
                liberam_dependentes: str = Form(""), fora_backlog: str = Form(""),
                gitlab_url: str = Form(""),
                gitlab_token_env: str = Form("GITLAB_TOKEN"),
                timeout_min: float = Form(config.DEFAULTS["timeout_min"]),
                max_custo_usd: float = Form(config.DEFAULTS["max_custo_usd"]),
                silencio_min: float = Form(config.DEFAULTS["silencio_min"]),
                modelo_areas: str = Form(""), modelo_implementar: str = Form(""),
                modelo_pedido: str = Form(""), modelo_console: str = Form(""),
                modelo_revisor: str = Form(""), trava_areas: str = Form("")):
    cfg = config.load()
    cfg["modelos"] = {"areas": modelo_areas.strip(), "implementar": modelo_implementar.strip(),
                      "pedido": modelo_pedido.strip(), "console": modelo_console.strip(),
                      "revisor": modelo_revisor.strip()}
    cfg.update(max_paralelo=max(1, max_paralelo), modo_padrao=modo_padrao,
               max_paralelo_usuario=max(1, max_paralelo_usuario),
               timeout_min=max(0, timeout_min), max_custo_usd=max(0, max_custo_usd),
               silencio_min=max(0, silencio_min), trava_areas=bool(trava_areas),
               poll_op_min=max(1, poll_op_min), poll_merge_min=max(1, poll_merge_min),
               worktree_root=worktree_root.strip(), branch_pattern=branch_pattern.strip())
    cfg["status"].update(em_andamento=em_andamento.strip(), desenvolvido=desenvolvido.strip(),
                         liberam_dependentes=[s.strip() for s in liberam_dependentes.split(",")
                                              if s.strip()],
                         fora_backlog=[s.strip() for s in fora_backlog.split(",") if s.strip()])
    cfg["hosts"].setdefault("gitlab", {}).update(url=gitlab_url.strip(),
                                                 token_env=gitlab_token_env.strip())
    config.save(cfg)
    return back(request, "/config")


@app.post("/config/projeto")
def save_project(request: Request, key: str = Form(...), path: str = Form(""),
                 clone_url: str = Form(""),
                 base: str = Form(""), host: str = Form(""), remote_project: str = Form(""),
                 mr_via: str = Form(""), prompt: str = Form(""),
                 permission_mode: str = Form("acceptEdits"), allowed_tools: str = Form(""),
                 check_cmd: str = Form(""), worktree_links: str = Form(""),
                 revisor: str = Form(""), pipeline_auto: str = Form(""),
                 pipeline_tentativas: int = Form(config.PROJECT_DEFAULTS["pipeline_tentativas"]),
                 revisor_rodadas: int = Form(config.PROJECT_DEFAULTS["revisor_rodadas"]),
                 check_timeout_min: float = Form(config.PROJECT_DEFAULTS["check_timeout_min"]),
                 check_tentativas: int = Form(config.PROJECT_DEFAULTS["check_tentativas"]),
                 detectar: str = Form("")):
    cfg = config.load()
    key = key.strip()
    path = path.strip().replace("\\", "/")
    clone_url = clone_url.strip()

    def refuse(msg):
        with db.tx() as conn:
            flash(conn, None, msg, "erro")
        return back(request, "/config")

    if config.server_mode():
        # no servidor o repo mora no volume de dados, clonado com o token de quem salva
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", key):
            return refuse(f"chave de projeto invalida: {key!r}")
        path = str(runner.DATA_DIR / "repos" / key).replace("\\", "/")
        if not gitutil.is_repo(path):
            if not clone_url:
                return refuse(f"projeto '{key}': informe a URL de clone")
            try:
                gitutil.clone(clone_url, path)
            except (gitutil.GitError, subprocess.TimeoutExpired) as exc:
                return refuse(f"nao consegui clonar {clone_url}: {exc}. Confira o token do Git "
                              "no seu perfil")
            detectar = detectar or "1"
    elif not path:
        return refuse(f"projeto '{key}': informe a pasta do repositorio")
    entry = {"path": path, "clone_url": clone_url}
    if detectar and gitutil.is_repo(path):
        entry.update(gitutil.detect(path, cfg["hosts"]))
    else:
        entry.update(base=base.strip() or "main", host=host or "plain",
                     remote_project=remote_project.strip(), mr_via=mr_via, prompt=prompt.strip(),
                     permission_mode=permission_mode, check_cmd=check_cmd.strip(),
                     check_timeout_min=max(0.01, check_timeout_min),
                     check_tentativas=max(0, check_tentativas),
                     revisor=bool(revisor), revisor_rodadas=max(0, revisor_rodadas),
                     pipeline_auto=bool(pipeline_auto),
                     pipeline_tentativas=max(0, pipeline_tentativas),
                     worktree_links=[s.strip() for s in worktree_links.split(",") if s.strip()],
                     allowed_tools=[s.strip() for s in allowed_tools.split(",") if s.strip()]
                     or config.PROJECT_DEFAULTS["allowed_tools"])
    cfg["projetos"][key] = {**cfg["projetos"].get(key, {}), **entry}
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
    if config.server_mode():
        return PlainTextResponse("no servidor os projetos sao clonados por URL", status_code=400)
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
