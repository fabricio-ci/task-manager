"""Login pelo OpenProject, cofre dos tokens, visibilidade, permissoes e identidade das
execucoes (modo servidor)."""
import time

import pytest
from fastapi.testclient import TestClient

from app import auth, cofre, config, db, runner, scheduler, users


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "tm.db")
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "tm.toml")
    monkeypatch.setenv("TM_SECRET_KEY", "chave-de-teste")
    monkeypatch.setenv("OPENPROJECT_URL", "http://op.local")
    monkeypatch.setenv("OP_OAUTH_CLIENT_ID", "cid")
    monkeypatch.setenv("OP_OAUTH_CLIENT_SECRET", "csecret")
    monkeypatch.delenv("TM_ADMINS", raising=False)
    monkeypatch.delenv("TM_MODO", raising=False)
    db.init()
    return tmp_path


def make_user(uid, login, admin=False, **profile):
    me = {"id": uid, "login": login, "name": login.title(), "email": f"{login}@x"}
    users.upsert_login(me, admin, f"access-{uid}", f"refresh-{uid}", time.time() + 3600)
    if profile:
        users.save_profile(uid, **profile)
    return users.get(uid)


def add_task(op_id, assignee_id=None, state="backlog", owner_id=None, grupo_de=None):
    with db.tx() as conn:
        conn.execute("INSERT INTO task (op_id, project, subject, state, assignee_id, owner_id, "
                     "grupo_de, queue_pos) VALUES (?, 'proj', ?, ?, ?, ?, ?, ?)",
                     (op_id, f"Task {op_id}", state, assignee_id, owner_id, grupo_de, op_id))


COMPLETE = {"claude_token": "sk-ant-oat-aaaa", "claude_token_tipo": "oauth",
            "git_token": "glpat-bbbb", "git_host": "gitlab"}


# --- cofre e usuarios --------------------------------------------------------

def test_tokens_are_stored_encrypted(env):
    user = make_user(10, "ana", **COMPLETE)
    raw = db.one("SELECT claude_token, git_token, op_access_token FROM usuario "
                 "WHERE op_user_id = 10")
    assert "sk-ant-oat-aaaa" not in str(raw) and "glpat-bbbb" not in str(raw)
    assert users.secret(user, "claude_token") == "sk-ant-oat-aaaa"
    assert users.masked(user, "git_token") == "…bbbb"
    assert users.missing(user) == []
    assert users.missing(make_user(11, "bia")) == ["credencial do Claude",
                                                   "token do GitLab/GitHub"]


def test_other_secret_key_cannot_read_tokens(env, monkeypatch):
    token = cofre.encrypt("segredo")
    monkeypatch.setenv("TM_SECRET_KEY", "outra-chave")
    assert cofre.decrypt(token) is None


# --- login OAuth -------------------------------------------------------------

class FakeRequest:
    def __init__(self):
        self.session = {}
        self.base_url = "http://tm.local/"


def test_login_flow_creates_user_and_admin_from_tm_admins(env, monkeypatch):
    monkeypatch.setenv("TM_ADMINS", "Chefe")
    calls = []
    monkeypatch.setattr(auth, "_post_token", lambda form: calls.append(form) or {
        "access_token": "AT", "refresh_token": "RT", "expires_in": 7200})
    monkeypatch.setattr(auth, "_me", lambda access: {
        "id": 42, "login": "chefe", "name": "Chefe", "email": "c@x", "status": "active"})
    req = FakeRequest()
    url = auth.login_url(req, "/task/5")
    assert url.startswith("http://op.local/oauth/authorize?") and "code_challenge=" in url
    state, verifier = req.session["oauth"]["state"], req.session["oauth"]["verifier"]
    assert auth.finish_login(req, "code-1", state) == "/task/5"
    assert calls[0]["code_verifier"] == verifier and calls[0]["code"] == "code-1"
    assert calls[0]["redirect_uri"] == "http://tm.local/auth/callback"
    assert req.session == {"uid": 42}
    user = users.get(42)
    assert user["admin"] == 1 and users.secret(user, "op_access_token") == "AT"


def test_login_never_redirects_outside(env, monkeypatch):
    monkeypatch.setattr(auth, "_post_token", lambda form: {"access_token": "AT"})
    monkeypatch.setattr(auth, "_me", lambda access: {"id": 8, "login": "z", "status": "active"})
    for evil in ("//evil.com/x", "/\\evil.com", "https://evil.com"):
        req = FakeRequest()
        auth.login_url(req, evil)
        assert auth.finish_login(req, "c", req.session["oauth"]["state"]) == "/"


def test_callback_with_wrong_state_is_refused(env):
    req = FakeRequest()
    auth.login_url(req)
    with pytest.raises(auth.AuthError):
        auth.finish_login(req, "code", "estado-forjado")


def test_locked_op_user_cannot_enter(env, monkeypatch):
    monkeypatch.setattr(auth, "_post_token", lambda form: {"access_token": "AT"})
    monkeypatch.setattr(auth, "_me", lambda access: {"id": 7, "login": "x", "status": "locked"})
    req = FakeRequest()
    auth.login_url(req)
    with pytest.raises(auth.AuthError, match="locked"):
        auth.finish_login(req, "c", req.session["oauth"]["state"])
    assert users.get(7) is None


def test_op_token_refreshes_and_marks_reconnect_on_failure(env, monkeypatch):
    user = make_user(10, "ana")
    assert auth.op_token(user) == "access-10"            # ainda valido: sem refresh
    users.save_tokens(10, "velho", "refresh-10", time.time() + 10)
    monkeypatch.setattr(auth, "_post_token", lambda form: {
        "access_token": "novo", "refresh_token": "refresh-2", "expires_in": 7200})
    assert auth.op_token(users.get(10)) == "novo"
    assert users.secret(users.get(10), "op_refresh_token") == "refresh-2"

    users.save_tokens(10, "velho", "refresh-2", time.time() - 1)

    def refuse(form):
        raise auth.AuthError("refresh revogado")
    monkeypatch.setattr(auth, "_post_token", refuse)
    assert auth.op_token(users.get(10)) is None
    assert users.get(10)["reconectar"] == "refresh revogado"


# --- visibilidade e permissoes ----------------------------------------------

def test_visibility_mine_unassigned_and_group(env):
    ana = make_user(10, "ana")
    add_task(1, assignee_id=10)
    add_task(2)                             # sem responsavel
    add_task(3, assignee_id=20)             # de outro
    add_task(4, assignee_id=20, owner_id=10)  # outro e responsavel, mas ana disparou
    add_task(5, assignee_id=20)             # lider de outro...
    add_task(6, assignee_id=10, grupo_de=5)  # ...com membro da ana: o grupo aparece
    tasks = db.query("SELECT * FROM task")
    assert db.visible_ids(ana, tasks) == {1, 2, 4, 5, 6}
    assert db.visible_ids({**ana, "admin": 1}, tasks) == {1, 2, 3, 4, 5, 6}


def test_routes_respect_login_admin_and_owner(env, login_as):
    from app.main import app
    client = TestClient(app)
    ana = make_user(10, "ana")
    add_task(1, assignee_id=10, state="falhou", owner_id=20)
    add_task(3, assignee_id=20)

    login_as(None)
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert client.post("/task/1/fila").status_code == 401

    login_as(ana)
    assert client.get("/task/3").status_code == 403            # task de outro
    assert client.get("/config").status_code == 403            # so admin
    assert client.post("/task/1/retentar").status_code == 403  # execucao de outro
    board = client.get("/partials/board").text
    assert "#1" in board and "#3" not in board


def test_console_chat_belongs_to_creator(env, login_as):
    from app import console
    from app.main import app
    client = TestClient(app)
    ana, bia = make_user(10, "ana"), make_user(11, "bia")
    chat_id = console.create(None, 10)
    login_as(bia)
    assert client.get(f"/console/{chat_id}").status_code == 403
    login_as(ana)
    assert client.get(f"/console/{chat_id}").status_code == 200


# --- identidade das execucoes ------------------------------------------------

def test_subprocess_env_uses_the_owner_credentials_only(env, monkeypatch):
    ana = make_user(10, "ana", **COMPLETE, git_nome="Ana", git_email="ana@x")
    assert users.subprocess_env(ana) is None                   # modo local: ambiente da maquina
    monkeypatch.setenv("TM_MODO", "servidor")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "chave-do-servidor")
    monkeypatch.setenv("GITLAB_TOKEN", "token-do-servidor")
    out = users.subprocess_env(ana)
    assert out["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat-aaaa"
    assert "ANTHROPIC_API_KEY" not in out
    assert out["GITLAB_TOKEN"] == out["TM_GIT_TOKEN"] == "glpat-bbbb"
    assert out["GIT_AUTHOR_EMAIL"] == "ana@x" and out["GIT_ASKPASS"].endswith("git_askpass.sh")
    assert out["CLAUDE_CONFIG_DIR"].replace("\\", "/").endswith("users/10/claude")
    bia = make_user(11, "bia")
    out = users.subprocess_env(bia)
    assert "TM_GIT_TOKEN" not in out and "GITLAB_TOKEN" not in out
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in out and "ANTHROPIC_API_KEY" not in out
    with users.acting_as(ana):
        assert users.subprocess_env()["TM_GIT_TOKEN"] == "glpat-bbbb"


def test_server_mode_requires_profile_and_refuses_terminal(env, monkeypatch, tmp_path):
    monkeypatch.setenv("TM_MODO", "servidor")
    cfg = config.load()
    cfg["projetos"]["proj"] = {"path": str(tmp_path), "base": "main"}
    config.save(cfg)
    add_task(1, state="fila")
    with pytest.raises(runner.RunError, match="terminal"):
        runner.start(1, "terminal", user=make_user(10, "ana", **COMPLETE))
    with pytest.raises(runner.RunError, match="perfil incompleto"):
        runner.start(1, "agente", user=make_user(11, "bia"))
    with pytest.raises(runner.RunError, match="sem usuario"):
        runner.start(1, "agente")
    assert db.get_task(1)["state"] == "fila"


def test_auto_dispatch_only_for_assignee_with_profile(env, monkeypatch):
    cfg = config.load()
    ana = make_user(10, "ana", **COMPLETE)
    make_user(11, "bia")
    assert scheduler.auto_owner({"assignee_id": None}, cfg, {}) == {}   # local: maquina
    monkeypatch.setenv("TM_MODO", "servidor")
    assert scheduler.auto_owner({"assignee_id": None}, cfg, {}) is None  # sem dono: manual
    assert scheduler.auto_owner({"assignee_id": 11}, cfg, {}) is None    # perfil incompleto
    assert scheduler.auto_owner({"assignee_id": 10}, cfg, {})["op_user_id"] == 10
    busy = {10: cfg["max_paralelo_usuario"]}
    assert scheduler.auto_owner({"assignee_id": 10}, cfg, busy) is None  # no limite dele
    assert ana


def test_reorder_keeps_hidden_tasks_in_place(env, login_as):
    from app.main import app
    ana = make_user(10, "ana")
    for op_id, owner in ((1, 10), (2, 20), (3, 10), (4, 20)):
        add_task(op_id, assignee_id=owner, state="fila")
    login_as(ana)
    TestClient(app).post("/fila/ordem", data={"ids": "3,1"})
    order = [t["op_id"] for t in db.query("SELECT op_id FROM task ORDER BY queue_pos")]
    assert order == [3, 2, 1, 4]


def test_new_pages_render(env, login_as, monkeypatch):
    from app.main import app
    client = TestClient(app)
    login_as(None)
    page = client.get("/login?next=/perfil").text
    assert "Entrar com o OpenProject" in page and "next=/perfil" in page
    monkeypatch.delenv("OP_OAUTH_CLIENT_ID")
    assert "Aplicativos OAuth" in client.get("/login").text
    monkeypatch.setenv("TM_MODO", "servidor")
    ana = make_user(10, "ana")
    login_as(ana)
    page = client.get("/perfil").text
    assert "claude setup-token" in page and "write_repository" in page and "falta" in page
    assert "perfil está incompleto" in client.get("/custos").text
    login_as({**make_user(11, "chefe", admin=True, **COMPLETE)})
    page = client.get("/usuarios").text
    assert "ana" in page and "falta credencial do Claude" in page
    assert "URL de clone" in client.get("/config").text

def test_board_has_dev_filter(env, login_as):
    from app.main import app
    chefe = make_user(11, "chefe", admin=True)
    make_user(10, "ana")
    add_task(1, assignee_id=10)
    add_task(2)
    add_task(3, assignee_id=11, owner_id=10)
    login_as(chefe)
    page = TestClient(app).get("/").text
    assert 'id="filtro-dev"' in page and 'data-me="11"' in page
    assert '<option value="10">Ana</option>' in page
    assert 'data-devs="10" data-sem=""' in page
    assert 'data-devs="" data-sem="1"' in page
    assert 'data-devs="10 11" data-sem=""' in page
