"""Fluxo completo do runner com git real (repo temporario) e um `claude` falso.

Cobre: worktree a partir de origin/<base>, leitura do stream-json, JSON final,
transicao executando -> mr_aberto, guarda de area e deteccao de merge (plain).
"""
import json
import re
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from app import config, db, gitutil, merge_watch, runner, scheduler

FAKE_CLAUDE = textwrap.dedent("""
    import json, subprocess, sys
    sys.stdin.read()
    def emit(ev): print(json.dumps(ev), flush=True)
    emit({"type": "system", "subtype": "init", "model": "fake"})
    emit({"type": "system", "subtype": "permission_denied", "tool_name": "PowerShell",
          "message": "bloqueado fora do worktree"})
    open("auth/novo.py", "w").write("x = 1\\n")
    open("fora.txt", "w").write("fora\\n")
    subprocess.run(["git", "add", "-A"], check=True)
    subprocess.run(["git", "commit", "-qm", "#1 feito"], check=True)
    branch = subprocess.check_output(["git", "branch", "--show-current"], text=True).strip()
    subprocess.run(["git", "push", "-q", "-u", "origin", branch], check=True)
    final = {"status": "ok", "mr_url": None, "resumo": "feito"}
    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "pronto"}]}})
    emit({"type": "result", "subtype": "success", "result": json.dumps(final),
          "total_cost_usd": 0.01})
""")


def sh(cwd, *cmd):
    subprocess.run(cmd, cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def env(tmp_path, monkeypatch):
    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    sh(tmp_path, "git", "init", "-q", "--bare", "-b", "main", str(origin))
    sh(tmp_path, "git", "clone", "-q", str(origin), str(repo))
    sh(repo, "git", "config", "user.email", "t@t")
    sh(repo, "git", "config", "user.name", "t")
    (repo / "auth").mkdir()
    (repo / "auth" / "a.py").write_text("a = 1\n")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "init")
    sh(repo, "git", "push", "-q", "origin", "HEAD:main")

    fake = tmp_path / "fake_claude.py"
    fake.write_text(FAKE_CLAUDE)
    if sys.platform == "win32":
        launcher = tmp_path / "claude.cmd"
        launcher.write_text(f'@"{sys.executable}" "{fake}" %*\n')
    else:
        launcher = tmp_path / "claude"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n')
        launcher.chmod(0o755)
    monkeypatch.setenv("CLAUDE_BIN", str(launcher))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@t")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@t")

    cfg_path = tmp_path / "tm.toml"
    monkeypatch.setattr(config, "CONFIG_PATH", cfg_path)
    cfg = config.load()
    cfg["worktree_root"] = str(tmp_path / "wts")
    cfg["projetos"]["proj"] = {"path": str(repo), "base": "main", "host": "plain"}
    config.save(cfg)

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "tm.db")
    monkeypatch.setattr(runner, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(runner, "PROMPT_DIR", tmp_path / "prompts")
    monkeypatch.setattr(runner, "HOOK_DIR", tmp_path / "hooks")
    moves = []
    monkeypatch.setattr(runner.op, "move",
                        lambda op_id, status, assignee=None: moves.append(status)
                        or ("Novo", "Fulano", 77))
    db.init()
    with db.tx() as conn:
        conn.execute("INSERT INTO task (op_id, project, subject, state, areas_status) "
                     "VALUES (1, 'proj', 'Minha task', 'fila', 'ok')")
        conn.execute("INSERT INTO area (task_id, path, origem) VALUES (1, 'auth/', 'manual')")
    return {"repo": repo, "origin": origin, "moves": moves, "tmp": tmp_path}


def wait_state(op_id, states, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        task = db.get_task(op_id)
        if task["state"] in states:
            return task
        time.sleep(0.3)
    raise AssertionError(f"estado final: {db.get_task(op_id)}")


def test_agent_flow_until_merge(env):
    runner.start(1, "agente")
    task = wait_state(1, ("mr_aberto", "falhou"))
    assert task["state"] == "mr_aberto", db.query("SELECT * FROM event")
    assert task["branch"] == "feat/1-minha-task"
    for _ in range(50):                  # o move para Desenvolvido vem logo apos o estado
        if len(env["moves"]) == 2:
            break
        time.sleep(0.1)
    assert env["moves"] == ["Em andamento", "Desenvolvido"]
    assert db.get_task(1)["assignee"] == "Fulano"      # preenchido pelo move

    run = db.one("SELECT * FROM run WHERE task_id = 1")
    assert run["exit_code"] == 0 and run["cost_usd"] == 0.01
    assert json.loads(run["result"])["status"] == "ok"

    # o guard so olha 'executando'; simula a checagem no worktree
    files = gitutil.changed_files(task["worktree_path"], "main")
    assert files == ["auth/novo.py", "fora.txt"]

    # ainda nao mergeado: o branch existe no remote com commit proprio
    merge_watch.check()
    assert db.get_task(1)["state"] == "mr_aberto"

    # merge no main (como o host faria) -> watcher detecta
    sh(env["repo"], "git", "fetch", "-q", "origin")
    sh(env["repo"], "git", "merge", "-q", "--no-ff", "-m", "merge", "origin/feat/1-minha-task")
    sh(env["repo"], "git", "push", "-q", "origin", "HEAD:main")
    merge_watch.check()
    assert db.get_task(1)["state"] == "mergeada"


def test_unconfirmable_merge_says_why_and_can_be_marked_by_hand(env):
    from fastapi.testclient import TestClient
    from app.main import app
    runner.start(1, "agente")
    task = wait_state(1, ("mr_aberto", "falhou"))
    assert task["state"] == "mr_aberto"
    # squash merge com "apagar branch de origem", sem API: o git so ve o branch sumir
    sh(env["repo"], "git", "push", "-q", "origin", "--delete", task["branch"])
    merge_watch.check()
    merge_watch.check()                                 # avisa uma vez so
    task = db.get_task(1)
    assert task["state"] == "mr_aberto"
    assert task["last_error"].startswith("MR: nao consegui confirmar o merge")
    alerts = db.query("SELECT msg FROM event WHERE msg LIKE 'MR: %'")
    assert len(alerts) == 1
    client = TestClient(app)
    assert "nao consegui confirmar o merge" in client.get("/partials/board").text
    assert 'action="/task/1/mergeada"' in client.get("/task/1").text

    client.post("/task/1/mergeada", follow_redirects=False)
    task = db.get_task(1)
    assert task["state"] == "mergeada" and task["merged_at"] and task["last_error"] is None
    client.post("/task/1/mergeada", follow_redirects=False)    # so a partir de MR aberto
    assert db.one("SELECT COUNT(*) AS n FROM event WHERE msg LIKE "
                  "'%marcada como mergeada manualmente'")["n"] == 1


def test_one_broken_task_does_not_stop_the_watcher(env, monkeypatch):
    from app import hosts
    _add_task(3, "Boa", "b/", state="mr_aberto")
    with db.tx() as conn:                               # a quebrada (#1) vem antes da boa (#3)
        conn.execute("UPDATE task SET state = 'mr_aberto', branch = 'feat/quebrada' "
                     "WHERE op_id = 1")
        conn.execute("UPDATE task SET branch = 'feat/ok' WHERE op_id = 3")

    def status(self, branch, known_url=None):
        if branch == "feat/quebrada":
            raise subprocess.TimeoutExpired("git fetch", 180)
        return {"state": "mergeado", "url": known_url}

    monkeypatch.setattr(hosts.PlainHost, "mr_status", status)
    merge_watch.check()
    assert db.get_task(3)["state"] == "mergeada"
    broken = db.get_task(1)
    assert broken["state"] == "mr_aberto"
    assert broken["last_error"].startswith("MR: nao consegui consultar o MR: TimeoutExpired")
    merge_watch.check(only=1)                           # o botao nao estoura mais
    assert db.one("SELECT COUNT(*) AS n FROM event WHERE msg LIKE 'MR: %'")["n"] == 1

    # o MR volta a ser lido: o aviso do watcher sai do card
    monkeypatch.setattr(hosts.PlainHost, "mr_status",
                        lambda self, branch, known_url=None: {"state": "aberto", "url": None})
    merge_watch.check(only=1)
    assert db.get_task(1)["last_error"] is None


def test_guard_flags_files_outside_areas(env, monkeypatch):
    runner.start(1, "terminal")
    task = wait_state(1, ("executando",))
    for _ in range(100):
        task = db.get_task(1)
        if task["worktree_path"]:
            break
        time.sleep(0.2)
    wt = task["worktree_path"]
    open(f"{wt}/fora.txt", "w").write("x\n")
    with db.tx() as conn:
        conn.execute("INSERT INTO task (op_id, project, subject, state, areas_status) "
                     "VALUES (2, 'proj', 'Outra', 'mr_aberto', 'ok')")
        conn.execute("INSERT INTO area (task_id, path, origem) VALUES (2, 'fora.txt', 'manual')")
    runner.guard()
    task = db.get_task(1)
    assert "fora.txt" in db.query("SELECT path FROM area WHERE task_id = 1 AND origem = 'diff'")[0]["path"]
    assert task["alert"] == "invadiu area de #2 (fora.txt)"
    assert runner.terminal_command(wt, "p.md").startswith(f'cd "{wt}"')


def _add_task(op_id, subject, area, state="fila"):
    with db.tx() as conn:
        conn.execute("INSERT INTO task (op_id, project, subject, state, areas_status) "
                     "VALUES (?, 'proj', ?, ?, 'ok')", (op_id, subject, state))
        conn.execute("INSERT INTO area (task_id, path, origem) VALUES (?, ?, 'manual')",
                     (op_id, area))


def test_group_runs_as_one_mr(env):
    _add_task(2, "Complemento", "fora.txt", state="backlog")
    with db.tx() as conn:
        db.join_group(conn, 2, 1)
    assert db.get_task(2)["state"] == "fila"            # herda o estado do lider
    with pytest.raises(runner.RunError):
        runner.start(2, "agente")                       # membro nao dispara sozinho

    runner.start(1, "agente")
    task = wait_state(1, ("mr_aberto", "falhou"))
    assert task["state"] == "mr_aberto", db.query("SELECT * FROM event")
    member = db.get_task(2)
    assert member["state"] == "mr_aberto"
    assert member["branch"] == task["branch"] == "feat/1-minha-task"
    assert member["worktree_path"] == task["worktree_path"]
    for _ in range(50):                                 # o move vem logo apos o estado
        if len(env["moves"]) == 4:
            break
        time.sleep(0.1)
    assert env["moves"] == ["Em andamento"] * 2 + ["Desenvolvido"] * 2

    prompt = (env["tmp"] / "prompts" / "1.md").read_text(encoding="utf-8")
    assert "## Task #1: Minha task" in prompt and "## Task #2: Complemento" in prompt
    assert "`fora.txt`" in prompt                       # areas do grupo inteiro

    with pytest.raises(db.GroupError):
        with db.tx() as conn:
            db.leave_group(conn, 2)                     # grupo em andamento: fixo

    sh(env["repo"], "git", "fetch", "-q", "origin")
    sh(env["repo"], "git", "merge", "-q", "--no-ff", "-m", "merge", "origin/feat/1-minha-task")
    sh(env["repo"], "git", "push", "-q", "origin", "HEAD:main")
    merge_watch.check()
    assert db.get_task(1)["state"] == db.get_task(2)["state"] == "mergeada"


def test_join_and_leave_group(env):
    _add_task(2, "Outra", "b/")
    _add_task(3, "Terceira", "c/")
    with db.tx() as conn:
        conn.execute("INSERT INTO task (op_id, project, subject, state) "
                     "VALUES (9, 'x', 'Outro projeto', 'fila')")
        db.join_group(conn, 3, 2)
        db.join_group(conn, 2, 1)                       # leva o grupo de #2 junto
        assert db.member_ids(conn, 1) == [2, 3]
        with pytest.raises(db.GroupError, match="mesmo projeto"):
            db.join_group(conn, 9, 1)
        with pytest.raises(db.GroupError, match="ja esta"):
            db.join_group(conn, 3, 2)
        db.leave_group(conn, 3)
        assert db.member_ids(conn, 1) == [2]
        assert db.promote_member(conn, 1) == 2          # lider saiu: #2 assume
        assert db.lead_of(2) == 2 and db.member_ids(conn, 1) == []


def test_group_release_uses_union_of_areas_and_deps(env):
    _add_task(2, "Membro", "b/")
    _add_task(5, "Ativa", "b/x.py", state="executando")
    with db.tx() as conn:
        db.join_group(conn, 2, 1)
        conn.execute("INSERT INTO dep (task_id, depende_de) VALUES (2, 1)")  # interna: ignorada
    assert scheduler.evaluate() == []
    assert db.get_task(1)["block_reason"] == "conflito em b/ com #5"

    with db.tx() as conn:
        db.set_state(conn, 5, "mergeada")
        conn.execute("DELETE FROM area WHERE task_id = 2")
    scheduler.evaluate()
    assert db.get_task(1)["block_reason"] == "aguardando areas de #2"

    with db.tx() as conn:
        conn.execute("INSERT INTO area (task_id, path, origem) VALUES (2, 'b/', 'manual')")
    assert [t["op_id"] for t in scheduler.evaluate()] == [1]   # so o lider


def test_group_selected_from_board(env):
    from fastapi.testclient import TestClient
    from app.main import app
    _add_task(2, "Backlog", "b/", state="backlog")
    _add_task(3, "Fila", "c/")
    with db.tx() as conn:
        conn.execute("UPDATE task SET queue_pos = 5 WHERE op_id = 1")
        conn.execute("UPDATE task SET queue_pos = 2 WHERE op_id = 3")
    client = TestClient(app)          # sem `with`: nao sobe os loops
    client.post("/grupo", data={"ids": "2,1,3"}, follow_redirects=False)
    assert db.lead_of(1) == db.lead_of(2) == 3        # primeira da fila lidera
    assert db.get_task(2)["state"] == "fila"
    assert 'class="sel"' in client.get("/partials/board").text


def test_ungroup_from_board(env):
    from fastapi.testclient import TestClient
    from app.main import app
    _add_task(2, "B", "b/")
    _add_task(3, "C", "c/")
    client = TestClient(app)
    client.post("/grupo", data={"ids": "1,2,3"}, follow_redirects=False)
    html = client.get("/partials/board").text
    assert 'action="/task/2/grupo/sair"' in html and 'action="/task/1/grupo/sair"' in html
    client.post("/task/2/grupo/sair", follow_redirects=False)       # x no membro
    assert db.lead_of(2) == 2 and db.lead_of(3) == 1
    client.post("/task/1/grupo/sair", follow_redirects=False)       # desfazer grupo
    assert db.lead_of(3) == 3 and db.get_task(3)["state"] == "fila"


def test_queue_entry_respects_priority(env, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    monkeypatch.setattr(scheduler, "priority_ranks", lambda: scheduler.DEFAULT_RANKS)
    with db.tx() as conn:   # fila: #1 Alta, #4 Normal
        conn.execute("UPDATE task SET priority = 'Alta', queue_pos = 1 WHERE op_id = 1")
        conn.execute("INSERT INTO task (op_id, project, subject, state, priority, queue_pos) "
                     "VALUES (4, 'proj', 'N', 'fila', 'Normal', 2), "
                     "(5, 'proj', 'A', 'backlog', 'Alta', 99), "
                     "(6, 'proj', 'B', 'backlog', 'Baixa', 99), "
                     "(7, 'proj', 'M', 'backlog', 'Baixa', 99)")
    client = TestClient(app)
    for i in (5, 6):
        client.post(f"/task/{i}/fila", follow_redirects=False)
    order = [t["op_id"] for t in db.query(
        "SELECT op_id FROM task WHERE state = 'fila' ORDER BY queue_pos")]
    assert order == [1, 5, 4, 6]
    with db.tx() as conn:   # grupo Baixa + Alta entra como Alta
        db.join_group(conn, 7, 5)
        conn.execute("UPDATE task SET priority = 'Baixa' WHERE op_id = 5")
        conn.execute("UPDATE task SET priority = 'Alta' WHERE op_id = 7")
        assert scheduler.queue_pos_for(conn, 5, scheduler.DEFAULT_RANKS) == 1.5


def test_terminal_log_follows_claude_transcript(env, monkeypatch):
    claude_dir = env["tmp"] / "claude-home"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    runner.start(1, "terminal")
    for _ in range(100):
        run = db.one("SELECT * FROM run WHERE task_id = 1")
        if run:
            break
        time.sleep(0.2)
    wt = db.get_task(1)["worktree_path"]
    assert f"--session-id {run['session_id']}" in run["result"]
    assert runner.session_log(run, wt) is None          # comando ainda nao rodado

    folder = claude_dir / "projects" / re.sub(r"[^A-Za-z0-9]", "-", wt)
    folder.mkdir(parents=True)
    other = folder / "outra-sessao.jsonl"
    other.write_text("{}\n")
    assert runner.session_log(run, wt) == other          # sem a sessao: a mais recente
    mine = folder / f"{run['session_id']}.jsonl"
    mine.write_text(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Bash", "input": {"command": "git status"}}]}}) + "\n")
    assert runner.session_log(run, wt) == mine

    from app import main
    from fastapi.testclient import TestClient
    with db.tx() as conn:                                 # sessao encerrada: stream termina
        db.set_state(conn, 1, "mr_aberto", "teste")
    body = TestClient(main.app).get("/task/1/log/stream").text
    assert "> Bash: git status" in body and "event: fim" in body


FAKE_FOLLOWUP = textwrap.dedent("""
    import json, pathlib, sys
    here = pathlib.Path(__file__).parent
    (here / "argv.json").write_text(json.dumps(sys.argv[1:]))
    (here / "stdin.txt").write_text(sys.stdin.buffer.read().decode("utf-8"), encoding="utf-8")
    reply = (here / "reply.txt").read_text(encoding="utf-8")
    print(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": reply}]}}), flush=True)
    print(json.dumps({"type": "result", "subtype": "success", "result": reply,
                      "session_id": "sessao-retomada"}), flush=True)
""")

FAILED_PIPELINE = {"id": 9, "status": "falhou", "url": "http://gl/p/-/pipelines/9",
                   "jobs": [{"id": 77, "name": "pytest", "stage": "test",
                             "url": "http://gl/p/-/jobs/77"}]}


def _wait_run(kind, n, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        runs = db.query("SELECT * FROM run WHERE kind = ? AND finished_at IS NOT NULL", (kind,))
        if len(runs) >= n and not runner.is_live(1):
            return runs[-1]
        time.sleep(0.2)
    raise AssertionError(db.query("SELECT * FROM run"))


def test_pipeline_failure_shows_on_board_and_agent_fixes_it(env, monkeypatch):
    from fastapi.testclient import TestClient
    from app import hosts
    from app.main import app
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(env["tmp"] / "claude-home"))
    runner.start(1, "agente")
    task = wait_state(1, ("mr_aberto", "falhou"))
    assert task["state"] == "mr_aberto"
    client = TestClient(app)
    cfg = config.load()
    mr = "http://gl/p/-/merge_requests/3"

    # o watcher grava o pipeline do MR e avisa uma vez por pipeline que falha
    st = {"state": "aberto", "url": mr, "pipeline": FAILED_PIPELINE}
    merge_watch._apply(db.get_task(1), st, cfg)
    merge_watch._apply(db.get_task(1), st, cfg)
    alerts = db.query("SELECT msg FROM event WHERE kind = 'alerta' AND msg LIKE 'pipeline%'")
    assert [a["msg"] for a in alerts] == ["pipeline do MR falhou: pytest (test)"]
    html = client.get("/partials/board").text
    assert "pipeline falhou" in html and 'action="/task/1/agente"' in html
    assert "http://gl/p/-/jobs/77" in html
    assert "O pipeline do MR falhou" in client.get("/task/1").text

    # "Corrigir": retoma a sessao que implementou, com o log do job no pedido
    (env["tmp"] / "fake_claude.py").write_text(FAKE_FOLLOWUP)
    reply = env["tmp"] / "reply.txt"
    reply.write_text('corrigi\n{"status": "ok", "mr_url": null, "resumo": "teste ajustado"}')
    sid = db.one("SELECT session_id FROM run WHERE task_id = 1")["session_id"]
    transcript = runner.session_file(task["worktree_path"], sid)
    transcript.parent.mkdir(parents=True)
    transcript.write_text("{}\n")
    monkeypatch.setattr(hosts.PlainHost, "job_log", lambda self, job: f"boom no job {job['id']}")
    client.post("/task/1/agente", follow_redirects=False)
    run = _wait_run("correcao", 1)
    argv = json.loads((env["tmp"] / "argv.json").read_text())
    assert argv[argv.index("--resume") + 1] == sid and "--session-id" not in argv
    sent = (env["tmp"] / "stdin.txt").read_text(encoding="utf-8")
    assert runner.PIPELINE_FIX in sent and "boom no job 77" in sent and "`pytest`" in sent
    assert "pedido_original" not in sent                # sessao retomada ja tem o contexto
    task = db.get_task(1)
    assert task["state"] == "mr_aberto" and task["mr_url"] == mr    # MR preservado
    assert task["pipeline"] is None                     # resultado antigo descartado
    assert run["session_id"] == "sessao-retomada"

    # pergunta: o agente so responde e a task volta para onde estava
    reply.write_text("alterei porque o teste dependia da ordem")
    client.post("/task/1/agente", data={"texto": "por que mudou o teste?"},
                follow_redirects=False)
    _wait_run("correcao", 2)
    task = db.get_task(1)
    assert task["state"] == "mr_aberto" and not task["last_error"]
    assert db.one("SELECT 1 AS x FROM event WHERE msg LIKE '%agente respondeu: alterei%'")

    # nao conseguiu: continua em MR aberto (o MR existe), com o erro no card
    reply.write_text('{"status": "falhou", "mr_url": null, "resumo": "sem acesso ao runner"}')
    client.post("/task/1/agente", data={"texto": "corrija"}, follow_redirects=False)
    _wait_run("correcao", 3)
    task = db.get_task(1)
    assert task["state"] == "mr_aberto" and task["last_error"] == "sem acesso ao runner"
    assert "sem acesso ao runner" in client.get("/partials/board").text


def test_followup_without_session_gives_original_request(env):
    runner.start(1, "agente")
    wait_state(1, ("mr_aberto", "falhou"))
    (env["tmp"] / "fake_claude.py").write_text(FAKE_FOLLOWUP)
    (env["tmp"] / "reply.txt").write_text("ok")
    with pytest.raises(runner.RunError):
        runner.followup(1, "  ")
    runner.followup(1, "ajuste o nome da funcao")
    assert runner.is_live(1) and db.get_task(1)["state"] == "executando"
    _wait_run("correcao", 1)
    argv = json.loads((env["tmp"] / "argv.json").read_text())
    assert "--resume" not in argv and "--session-id" in argv
    sent = (env["tmp"] / "stdin.txt").read_text(encoding="utf-8")
    assert "<pedido_original>" in sent and "Minha task" in sent
    assert "ajuste o nome da funcao" in sent
    with db.tx() as conn:
        db.set_state(conn, 1, "fila")
    with pytest.raises(runner.RunError):
        runner.followup(1, "x")


FAKE_HANG = textwrap.dedent("""
    import json, pathlib, sys, time
    (pathlib.Path(__file__).parent / "argv.json").write_text(json.dumps(sys.argv[1:]))
    sys.stdin.read()
    print(json.dumps({"type": "system", "subtype": "init"}), flush=True)
    time.sleep(120)
""")

FAKE_BUDGET = textwrap.dedent("""
    import json, sys
    sys.stdin.read()
    print(json.dumps({"type": "result", "subtype": "error_max_budget_usd", "is_error": True,
                      "total_cost_usd": 20.4}), flush=True)
    sys.exit(1)
""")


def _set_limits(**limits):
    cfg = config.load()
    cfg.update(limits)
    config.save(cfg)


def test_agent_past_time_limit_is_killed(env):
    (env["tmp"] / "fake_claude.py").write_text(FAKE_HANG)
    _set_limits(timeout_min=0.03)
    runner.start(1, "agente")
    task = wait_state(1, ("mr_aberto", "falhou"))
    assert task["state"] == "falhou"
    assert "passou do limite de 0.03 min" in task["last_error"]
    _wait_idle()
    assert db.one("SELECT finished_at FROM run WHERE task_id = 1")["finished_at"]
    argv = json.loads((env["tmp"] / "argv.json").read_text())
    assert argv[argv.index("--max-budget-usd") + 1] == "20"


def test_agent_past_cost_limit_says_so(env):
    (env["tmp"] / "fake_claude.py").write_text(FAKE_BUDGET)
    runner.start(1, "agente")
    task = wait_state(1, ("mr_aberto", "falhou"))
    assert task["state"] == "falhou"
    assert task["last_error"] == "atingiu o limite de custo de US$ 20"
    assert db.one("SELECT cost_usd FROM run WHERE task_id = 1")["cost_usd"] == 20.4


def test_no_limits_when_zero(env):
    (env["tmp"] / "fake_claude.py").write_text(FAKE_FOLLOWUP)
    (env["tmp"] / "reply.txt").write_text('{"status": "ok", "mr_url": null, "resumo": "ok"}')
    _set_limits(timeout_min=0, max_custo_usd=0)
    runner.start(1, "agente")
    assert wait_state(1, ("mr_aberto", "falhou"))["state"] == "mr_aberto"
    assert "--max-budget-usd" not in json.loads((env["tmp"] / "argv.json").read_text())


def test_recover_interrupted_on_startup(env):
    _add_task(2, "No terminal", "b/")
    _add_task(3, "Pedido ao agente", "c/", state="mr_aberto")
    _add_task(4, "Estimando", "d/")
    _add_task(5, "Sem run", "e/")
    with db.tx() as conn:
        for op_id in (1, 2, 5):
            db.set_state(conn, op_id, "executando", "agente disparado")
        db.set_state(conn, 3, "executando", "pedido ao agente: ajuste")
        conn.execute("UPDATE task SET areas_status = 'estimando' WHERE op_id = 4")
        conn.execute("INSERT INTO run (task_id, kind, started_at, pid) VALUES "
                     "(1, 'agente', '2026-01-01T10:00:00', 99999999), "
                     "(2, 'terminal', '2026-01-01T10:00:00', NULL), "
                     "(3, 'agente', '2026-01-01T09:00:00', 1), "
                     "(3, 'correcao', '2026-01-01T10:00:00', 99999999)")
        conn.execute("UPDATE run SET finished_at = '2026-01-01T09:30:00' "
                     "WHERE task_id = 3 AND kind = 'agente'")

    assert runner.recover_interrupted() == [1, 3, 5]
    one, two, three = db.get_task(1), db.get_task(2), db.get_task(3)
    assert one["state"] == "falhou" and one["last_error"] == runner.INTERRUPTED
    assert two["state"] == "executando"                 # terminal: o dev e quem roda
    assert three["state"] == "mr_aberto"                # o MR continua aberto
    assert three["last_error"] == runner.INTERRUPTED
    assert db.get_task(5)["state"] == "falhou"          # morreu antes de criar o run
    assert db.get_task(4)["areas_status"] == "pendente"
    runs = db.query("SELECT kind, finished_at FROM run ORDER BY id")
    assert [bool(r["finished_at"]) for r in runs] == [True, False, True, True]
    assert runner.recover_interrupted() == []           # segunda subida: nada a fazer


def test_silent_agent_is_killed_as_stuck(env):
    (env["tmp"] / "fake_claude.py").write_text(FAKE_HANG)
    _set_limits(silencio_min=0.03)                      # o tempo total (90 min) nao e o motivo
    runner.start(1, "agente")
    task = wait_state(1, ("mr_aberto", "falhou"))
    assert task["state"] == "falhou"
    assert task["last_error"] == "ficou 0.03 min sem dar sinal e foi encerrado"
    _wait_idle()


FAKE_LINGER = textwrap.dedent("""
    import json, sys, time
    sys.stdin.read()
    final = {"status": "ok", "mr_url": "http://git/mr/7", "resumo": "feito"}
    print(json.dumps({"type": "result", "subtype": "success", "result": json.dumps(final),
                      "total_cost_usd": 0.02}), flush=True)
    time.sleep(120)     # comando esquecido em segundo plano segura o processo
""")


def test_agent_that_answers_but_does_not_exit_is_closed(env, monkeypatch):
    (env["tmp"] / "fake_claude.py").write_text(FAKE_LINGER)
    monkeypatch.setattr(runner, "RESULT_GRACE_S", 1)
    t0 = time.time()
    runner.start(1, "agente")
    task = wait_state(1, ("mr_aberto", "falhou"), timeout=30)
    assert task["state"] == "mr_aberto" and task["mr_url"] == "http://git/mr/7"
    assert time.time() - t0 < 30
    _wait_idle()
    assert db.one("SELECT cost_usd FROM run WHERE task_id = 1")["cost_usd"] == 0.02
    assert any("processo nao fechou" in e["msg"] for e in
               db.query("SELECT msg FROM event WHERE task_id = 1 AND kind = 'alerta'"))


def test_model_per_kind_of_run(env):
    from app import claude_cli
    (env["tmp"] / "fake_claude.py").write_text(FAKE_FOLLOWUP)
    (env["tmp"] / "reply.txt").write_text('{"status": "ok", "mr_url": null, "resumo": "ok"}')
    argv = lambda: json.loads((env["tmp"] / "argv.json").read_text())
    runner.start(1, "agente")
    wait_state(1, ("mr_aberto", "falhou"))
    assert "--model" not in argv()                      # vazio: padrao do Claude Code

    _set_limits(modelos={"implementar": "opus", "pedido": " sonnet ", "console": "haiku"})
    assert claude_cli.model_args("areas") == []
    assert claude_cli.model_args("console") == ["--model", "haiku"]
    runner.followup(1, "ajuste")
    _wait_run("correcao", 1)
    assert argv()[argv().index("--model") + 1] == "sonnet"
    with db.tx() as conn:
        db.set_state(conn, 1, "fila")
    runner.start(1, "agente")
    wait_state(1, ("mr_aberto", "falhou"))
    assert argv()[argv().index("--model") + 1] == "opus"


# --- verificacao (check_cmd) e "aguardando voce" ---------------------------------

# Agente falso: grava cada chamada (argv + stdin), responde o proximo texto da fila
# replies.json e, se o pedido for a correcao da verificacao, cria o arquivo que a faz passar.
FAKE_SCRIPTED = textwrap.dedent("""
    import json, pathlib, sys
    here = pathlib.Path(__file__).parent
    stdin = sys.stdin.buffer.read().decode("utf-8")
    if "--json-schema" in sys.argv:                 # chamada do revisor independente
        seen = here / "reviews.json"
        log = json.loads(seen.read_text(encoding="utf-8")) if seen.exists() else []
        log.append({"argv": sys.argv[1:], "stdin": stdin})
        seen.write_text(json.dumps(log), encoding="utf-8")
        verdicts = json.loads((here / "verdicts.json").read_text(encoding="utf-8"))
        verdict = verdicts[min(len(log), len(verdicts)) - 1]
        if verdict == "lixo":
            print("nao sou json")
        else:
            print(json.dumps({"type": "result", "structured_output": verdict,
                              "total_cost_usd": 0.2}))
        sys.exit(0)
    calls = here / "calls.json"
    log = json.loads(calls.read_text(encoding="utf-8")) if calls.exists() else []
    log.append({"argv": sys.argv[1:], "stdin": stdin})
    calls.write_text(json.dumps(log), encoding="utf-8")
    replies = json.loads((here / "replies.json").read_text(encoding="utf-8"))
    reply = replies[min(len(log), len(replies)) - 1]
    if "Verificacao automatica falhou" in stdin and (here / "fix_on_request").exists():
        pathlib.Path("corrigido.flag").write_text("ok")
    print(json.dumps({"type": "result", "subtype": "success", "result": reply,
                      "session_id": "sessao-1", "total_cost_usd": 0.5}), flush=True)
""")

CHECK_SCRIPT = textwrap.dedent("""
    import pathlib, sys
    if pathlib.Path("corrigido.flag").exists():
        print("2 passed")
        sys.exit(0)
    print("FAILED test_x - assert 1 == 2")
    sys.exit(1)
""")

OK_REPLY = '{"status": "ok", "mr_url": null, "resumo": "feito"}'


def _scripted(env, replies, check=True, **project):
    """Instala o agente falso e, com `check`, um comando de verificacao no projeto."""
    tmp = env["tmp"]
    (tmp / "fake_claude.py").write_text(FAKE_SCRIPTED)
    (tmp / "replies.json").write_text(json.dumps(replies), encoding="utf-8")
    (tmp / "check.py").write_text(CHECK_SCRIPT)
    cfg = config.load()
    if check:
        project.setdefault("check_cmd", f'"{sys.executable}" "{tmp / "check.py"}"')
    cfg["projetos"]["proj"].update(project)
    config.save(cfg)
    return lambda: json.loads((tmp / "calls.json").read_text(encoding="utf-8"))


def _wait_idle(op_id=1, timeout=10):
    """A thread da execucao termina logo depois de gravar o estado final."""
    end = time.time() + timeout
    while runner.is_live(op_id) and time.time() < end:
        time.sleep(0.05)
    assert not runner.is_live(op_id)


def test_check_failure_goes_back_to_agent_until_it_passes(env):
    calls = _scripted(env, [OK_REPLY])
    (env["tmp"] / "fix_on_request").write_text("")
    runner.start(1, "agente")
    task = wait_state(1, ("mr_aberto", "falhou"))
    assert task["state"] == "mr_aberto", db.query("SELECT * FROM event")

    first, fix = calls()
    assert "check.py" in first["stdin"]                 # o agente sabe do comando de antemao
    assert "Verificacao automatica falhou" in fix["stdin"]
    assert "FAILED test_x - assert 1 == 2" in fix["stdin"] and "saiu com 1" in fix["stdin"]
    assert fix["argv"][fix["argv"].index("--resume") + 1] == "sessao-1"

    check = json.loads(task["verificacao"])
    assert check["ok"] and check["exit"] == 0 and "2 passed" in check["saida"]
    assert check["sha"] == gitutil.git(task["worktree_path"], "rev-parse", "HEAD")
    assert [r["kind"] for r in db.query("SELECT kind FROM run ORDER BY id")] == \
        ["agente", "correcao"]
    assert db.one("SELECT 1 AS x FROM event WHERE msg LIKE '%devolvido ao agente (correcao 1 de 2)'")
    for _ in range(50):
        if env["moves"] == ["Em andamento", "Desenvolvido"]:
            break
        time.sleep(0.1)
    assert env["moves"] == ["Em andamento", "Desenvolvido"]     # so depois de passar

    from fastapi.testclient import TestClient
    from app.main import app
    client = TestClient(app)
    assert "verificação passou" in client.get("/partials/board").text
    assert "2 passed" in client.get("/task/1").text


def test_check_still_failing_after_the_fixes_fails_the_task(env):
    calls = _scripted(env, [OK_REPLY], check_tentativas=1)      # ninguem cria o arquivo
    runner.start(1, "agente")
    task = wait_state(1, ("mr_aberto", "falhou"))
    assert task["state"] == "falhou"
    assert task["last_error"].startswith("verificacao falhou: ")
    assert task["last_error"].endswith("saiu com 1")
    assert len(calls()) == 2                            # a entrega + 1 correcao, e para
    assert not json.loads(task["verificacao"])["ok"]
    assert env["moves"] == ["Em andamento"]             # o card nao vai para Desenvolvido
    _wait_idle()

    from fastapi.testclient import TestClient
    from app.main import app
    html = TestClient(app).get("/task/1").text
    assert "FAILED test_x" in html and 'id="verificacao"' in html


def test_check_past_its_time_limit_counts_as_failure(env):
    _scripted(env, [OK_REPLY], check_tentativas=0, check_timeout_min=0.02,
              check_cmd=f'"{sys.executable}" -c "import time; time.sleep(60)"')
    runner.start(1, "agente")
    task = wait_state(1, ("mr_aberto", "falhou"))
    assert task["state"] == "falhou"
    assert "verificacao passou do limite de 0.02 min" in task["last_error"]


def test_agent_asks_a_decision_and_resumes_with_the_answer(env, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(env["tmp"] / "claude-home"))
    ask = json.dumps({"status": "precisa_decisao", "mr_url": None, "resumo": "parei no login",
                      "perguntas": [
                          {"pergunta": "Bloquear apos quantas tentativas?",
                           "opcoes": ["3", "5"], "padrao": "5"},
                          "Qual o texto do aviso?"]})
    calls = _scripted(env, [ask, OK_REPLY], check=False)
    _add_task(2, "Outra na mesma area", "auth/x.py")
    runner.start(1, "agente")
    task = wait_state(1, ("aguardando", "mr_aberto", "falhou"))
    assert task["state"] == "aguardando", db.query("SELECT * FROM event")
    assert env["moves"] == ["Em andamento"]             # o card continua em andamento
    asked = json.loads(task["perguntas"])["itens"]
    assert [q["pergunta"] for q in asked] == ["Bloquear apos quantas tentativas?",
                                               "Qual o texto do aviso?"]
    assert asked[0]["opcoes"] == ["3", "5"] and asked[0]["padrao"] == "5"
    _wait_idle()
    scheduler.evaluate()                                # a area continua reservada
    assert db.get_task(2)["block_reason"] == "conflito em auth/x.py com #1"
    assert db.one("SELECT COUNT(*) AS n FROM task WHERE state = 'executando'")["n"] == 0

    client = TestClient(app)
    board = client.get("/partials/board").text
    assert "Aguardando você" in board and "Bloquear apos quantas tentativas?" in board
    assert 'href="/task/1#decisao"' in board
    page = client.get("/task/1").text
    assert 'name="r0" value="5" checked' in page and 'name="o1"' in page

    # a sessao que perguntou existe nesta maquina: a resposta retoma ela
    transcript = runner.session_file(task["worktree_path"], "sessao-1")
    transcript.parent.mkdir(parents=True)
    transcript.write_text("{}\n")
    client.post("/task/1/responder", data={"r0": "3", "o1": "Conta bloqueada", "texto": "sem e-mail"},
                follow_redirects=False)
    task = wait_state(1, ("mr_aberto", "falhou", "aguardando"))
    assert task["state"] == "mr_aberto" and task["perguntas"] is None
    answer = calls()[1]
    answer["stdin"] = answer["stdin"].replace("\r\n", "\n")   # stdin em modo texto
    assert answer["argv"][answer["argv"].index("--resume") + 1] == "sessao-1"
    assert "1. Bloquear apos quantas tentativas?\n   Resposta: 3" in answer["stdin"]
    assert "Resposta: Conta bloqueada" in answer["stdin"] and "sem e-mail" in answer["stdin"]
    assert "pedido_original" not in answer["stdin"]
    with pytest.raises(runner.RunError):
        runner.answer(1, "de novo")                     # nao ha mais pergunta em aberto


def test_giving_up_on_a_pending_decision(env):
    ask = '{"status": "precisa_decisao", "perguntas": ["A ou B?"]}'
    _scripted(env, [ask], check=False)
    runner.start(1, "agente")
    wait_state(1, ("aguardando", "falhou"))
    runner.cancel(1)
    task = db.get_task(1)
    assert task["state"] == "falhou" and task["perguntas"] is None


def test_cancel_while_preparing_never_starts_the_agent(env, monkeypatch):
    """Cancelar enquanto o worktree e criado: o agente nao pode subir depois."""
    import threading
    _scripted(env, [OK_REPLY], check=False)
    entered, release = threading.Event(), threading.Event()
    real = runner.prepare_worktree

    def slow_prepare(*a, **kw):
        entered.set()
        release.wait(10)
        return real(*a, **kw)

    monkeypatch.setattr(runner, "prepare_worktree", slow_prepare)
    runner.start(1, "agente")
    assert entered.wait(10)
    runner.cancel(1)
    assert db.get_task(1)["state"] == "falhou"
    release.set()
    _wait_idle()
    assert db.get_task(1)["state"] == "falhou"
    assert not (env["tmp"] / "calls.json").exists()
    assert db.one("SELECT COUNT(*) AS n FROM run WHERE kind = 'agente'")["n"] == 0


def test_merged_task_left_in_backlog_can_be_marked_by_hand(env):
    """Task que acabou no backlog com o PR feito: "Marcar MR aberto" e o watcher fecha."""
    from fastapi.testclient import TestClient
    from app.main import app
    runner.start(1, "agente")
    task = wait_state(1, ("mr_aberto", "falhou"))
    _wait_idle()
    with db.tx() as conn:
        db.set_state(conn, 1, "backlog")
    sh(env["repo"], "git", "fetch", "-q", "origin")
    sh(env["repo"], "git", "merge", "-q", "--no-ff", "-m", "merge", f"origin/{task['branch']}")
    sh(env["repo"], "git", "push", "-q", "origin", "HEAD:main")
    client = TestClient(app)
    assert 'action="/task/1/mr-aberto"' in client.get("/task/1").text
    client.post("/task/1/mr-aberto", follow_redirects=False)
    merge_watch.check()
    assert db.get_task(1)["state"] == "mergeada"


def test_post_from_another_site_is_refused(env):
    from fastapi.testclient import TestClient
    from app.main import app
    client = TestClient(app)
    evil = client.post("/task/1/backlog", headers={"origin": "http://evil.example"},
                       follow_redirects=False)
    assert evil.status_code == 403 and db.get_task(1)["state"] == "fila"
    same = client.post("/task/1/backlog", headers={"origin": "http://testserver"},
                       follow_redirects=False)
    assert same.status_code == 303 and db.get_task(1)["state"] == "backlog"


# --- custos e pastas reaproveitadas no worktree -----------------------------------

def test_worktree_reuses_folders_from_the_repo_and_removal_keeps_them(env):
    repo = env["repo"]
    (repo / "node_modules" / "pkg").mkdir(parents=True)
    (repo / "node_modules" / "pkg" / "i.js").write_text("x")
    (repo / ".env").write_text("A=1\n")
    (repo / ".git" / "info" / "exclude").write_text("node_modules\n.env\n")
    cfg = config.load()
    cfg["projetos"]["proj"]["worktree_links"] = ["node_modules", ".env", "../fora", "nao-existe"]
    config.save(cfg)

    runner.start(1, "terminal")
    for _ in range(100):
        task = db.get_task(1)
        if task["worktree_path"] and db.one("SELECT 1 AS x FROM run WHERE task_id = 1"):
            break
        time.sleep(0.2)
    wt = Path(task["worktree_path"])
    assert (wt / "node_modules" / "pkg" / "i.js").read_text() == "x"
    assert gitutil.is_link(wt / "node_modules") and json.loads(task["links"]) == ["node_modules"]
    assert (wt / ".env").read_text() == "A=1\n" and not gitutil.is_link(wt / ".env")
    assert gitutil.changed_files(str(wt), "main") == []         # nada disso vira "alteracao"
    prompt = (env["tmp"] / "prompts" / "1.md").read_text(encoding="utf-8")
    assert "`node_modules`" in prompt and "rmdir" in prompt
    events = " | ".join(e["msg"] for e in db.query("SELECT msg FROM event WHERE task_id = 1"))
    assert "node_modules (link), .env (copia)" in events and "../fora: caminho invalido" in events

    # o `git worktree remove` seguiria o link e apagaria a pasta do repo: o link sai antes
    with db.tx() as conn:
        db.set_state(conn, 1, "falhou")
    runner.remove_worktree(1)
    assert not wt.exists()
    assert (repo / "node_modules" / "pkg" / "i.js").read_text() == "x"
    task = db.get_task(1)
    assert task["worktree_path"] is None and task["links"] is None


def test_costs_on_the_board_and_on_the_costs_page(env):
    from fastapi.testclient import TestClient
    from app.main import app
    now = db.now()
    with db.tx() as conn:
        conn.execute("UPDATE task SET state = 'mr_aberto' WHERE op_id = 1")
        conn.execute("INSERT INTO run (task_id, kind, started_at, finished_at, cost_usd) VALUES "
                     "(1, 'terminal', ?, NULL, NULL), (1, 'agente', ?, ?, 3.0), "
                     "(1, 'correcao', ?, ?, 1.5), (1, 'areas', ?, ?, 0.25)",
                     (now,) * 7)
        conn.execute("INSERT INTO chat (id, created_at, project) VALUES (1, ?, NULL)", (now,))
        conn.execute("INSERT INTO chat_msg (chat_id, at, role, text, cost_usd) "
                     "VALUES (1, ?, 'assistant', 'oi', 0.1)", (now,))
    client = TestClient(app)
    assert "US$ 4.75" in client.get("/partials/board").text
    task_page = client.get("/task/1").text
    assert "total da task US$ 4.75 em 3 execuções" in task_page
    page = client.get("/custos").text
    assert "US$ 4.85" in page and "estimar áreas" in page and "pedidos e correções" in page
    assert '<a href="/task/1">#1</a>' in page and "(console, todos os projetos)" in page


# --- conflito do MR com a base e revisor independente ------------------------------

def test_mr_conflict_with_base_shows_on_board_and_agent_fixes_it(env, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(env["tmp"] / "claude-home"))
    runner.start(1, "agente")                           # o agente falso publica fora.txt
    task = wait_state(1, ("mr_aberto", "falhou"))
    assert task["state"] == "mr_aberto"
    merge_watch.check()
    assert db.get_task(1)["conflito"] is None
    assert gitutil.merge_conflicts(str(env["repo"]), "main", task["branch"]) == []

    # alguem mergeia na base outra versao do mesmo arquivo
    (env["repo"] / "fora.txt").write_text("versao da base\n")
    sh(env["repo"], "git", "add", "-A")
    sh(env["repo"], "git", "commit", "-qm", "outra task")
    sh(env["repo"], "git", "push", "-q", "origin", "HEAD:main")
    merge_watch.check()
    merge_watch.check()                                 # avisa uma vez so
    assert json.loads(db.get_task(1)["conflito"]) == ["fora.txt"]
    alerts = db.query("SELECT msg FROM event WHERE msg LIKE 'MR em conflito%'")
    assert [a["msg"] for a in alerts] == ["MR em conflito com a base: fora.txt"]
    client = TestClient(app)
    board = client.get("/partials/board").text
    assert "Conflito com a base: fora.txt" in board and 'action="/task/1/agente"' in board
    assert runner.CONFLICT_FIX in client.get("/task/1").text

    # "Corrigir": o pedido leva os arquivos e manda trazer a base por merge
    (env["tmp"] / "fake_claude.py").write_text(FAKE_FOLLOWUP)
    (env["tmp"] / "reply.txt").write_text('{"status": "ok", "mr_url": null, "resumo": "resolvido"}')
    client.post("/task/1/agente", follow_redirects=False)
    _wait_run("correcao", 1)
    sent = (env["tmp"] / "stdin.txt").read_text(encoding="utf-8")
    assert runner.CONFLICT_FIX in sent and "- `fora.txt`" in sent
    assert "git merge origin/main" in sent
    task = db.get_task(1)
    assert task["state"] == "mr_aberto" and task["conflito"] is None    # sera conferido de novo


SERIOUS = {"veredito": "corrigir", "resumo": "falta validar a entrada",
           "achados": [{"gravidade": "importante", "arquivo": "auth/novo.py",
                        "descricao": "nao valida e-mail vazio", "evidencia": "auth/novo.py:3"},
                       {"gravidade": "critico", "descricao": "sem prova nenhuma", "evidencia": ""}],
           "nao_verificado": ["nao rodei os testes"]}
APPROVED = {"veredito": "aprovar", "resumo": "atende o pedido", "achados": []}


def _reviewed(env, replies, verdicts, **project):
    (env["tmp"] / "verdicts.json").write_text(json.dumps(verdicts), encoding="utf-8")
    calls = _scripted(env, replies, check=False, revisor=True, **project)
    reviews = lambda: json.loads((env["tmp"] / "reviews.json").read_text(encoding="utf-8"))
    return calls, reviews


def test_reviewer_findings_go_back_to_the_agent_then_it_approves(env):
    from fastapi.testclient import TestClient
    from app.main import app
    _set_limits(modelos={"revisor": "opus"})
    calls, reviews = _reviewed(env, [OK_REPLY], [SERIOUS, APPROVED])
    runner.start(1, "agente")
    task = wait_state(1, ("mr_aberto", "falhou"))
    assert task["state"] == "mr_aberto", db.query("SELECT * FROM event")

    first = reviews()[0]
    assert "Task #1: Minha task" in first["stdin"] and "revisor independente" in first["stdin"]
    argv = first["argv"]
    assert argv[argv.index("--allowedTools") + 1] == "Read,Grep,Glob"      # somente leitura
    assert argv[argv.index("--model") + 1] == "opus"
    fix = calls()[1]
    assert "Revisao independente pediu mudancas" in fix["stdin"]
    assert "nao valida e-mail vazio" in fix["stdin"] and "auth/novo.py:3" in fix["stdin"]
    assert "sem prova nenhuma" not in fix["stdin"]      # achado sem evidencia nao entra
    assert fix["argv"][fix["argv"].index("--resume") + 1] == "sessao-1"

    final = json.loads(task["revisao"])
    assert final["veredito"] == "aprovar" and final["rodada"] == 2 and len(reviews()) == 2
    assert final["sha"] == gitutil.git(task["worktree_path"], "rev-parse", "HEAD")
    runs = db.query("SELECT kind, cost_usd FROM run ORDER BY id")
    assert [r["kind"] for r in runs] == ["agente", "revisao", "correcao", "revisao"]
    assert sum(r["cost_usd"] for r in runs) == pytest.approx(1.4)

    client = TestClient(app)
    assert "revisão ok" in client.get("/partials/board").text
    page = client.get("/task/1").text
    assert 'id="revisao"' in page and "atende o pedido" in page
    assert "revisão independente" in client.get("/custos").text


def test_reviewer_never_holds_the_task(env):
    from fastapi.testclient import TestClient
    from app.main import app
    # pede mudancas de novo depois da unica rodada: segue para MR aberto, com o aviso a vista
    calls, reviews = _reviewed(env, [OK_REPLY], [SERIOUS])
    runner.start(1, "agente")
    task = wait_state(1, ("mr_aberto", "falhou"))
    assert task["state"] == "mr_aberto"
    assert len(calls()) == 2 and len(reviews()) == 2
    left = json.loads(task["revisao"])
    assert left["veredito"] == "corrigir" and [f["gravidade"] for f in left["achados"]] == \
        ["importante"]
    board = TestClient(app).get("/partials/board").text
    assert "revisão independente pede mudanças (1)" in board


def test_agent_refusing_the_review_keeps_the_delivery(env):
    refused = '{"status": "falhou", "mr_url": null, "resumo": "o achado nao procede"}'
    calls, reviews = _reviewed(env, [OK_REPLY, refused], [SERIOUS])
    runner.start(1, "agente")
    task = wait_state(1, ("mr_aberto", "falhou"))
    assert task["state"] == "mr_aberto" and not task["last_error"]
    assert len(reviews()) == 1
    assert db.one("SELECT 1 AS x FROM event WHERE msg LIKE "
                  "'o agente nao aplicou a revisao: o achado nao procede'")


def test_broken_review_does_not_block_and_followups_skip_it(env, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(env["tmp"] / "claude-home"))
    calls, reviews = _reviewed(env, [OK_REPLY], ["lixo"])
    runner.start(1, "agente")
    task = wait_state(1, ("mr_aberto", "falhou"))
    assert task["state"] == "mr_aberto" and task["revisao"] is None
    assert db.one("SELECT 1 AS x FROM event WHERE msg LIKE 'revisao independente nao concluiu%'")
    assert len(reviews()) == 1

    runner.followup(1, "troque o nome")                 # pedido do dev: sem nova revisao
    _wait_run("correcao", 1)
    assert db.get_task(1)["state"] == "mr_aberto" and len(reviews()) == 1


# --- trava de areas (hook) e correcao automatica do pipeline -------------------------

def _prepared(op_id=1):
    """Task com worktree pronto (modo terminal: nenhum agente e iniciado)."""
    runner.start(op_id, "terminal")
    for _ in range(100):
        task = db.get_task(op_id)
        if task["worktree_path"] and db.one("SELECT 1 AS x FROM run WHERE task_id = ?", (op_id,)):
            return task
        time.sleep(0.2)
    raise AssertionError(task)


def test_area_hook_blocks_other_tasks_files_before_the_write(env):
    from app import area_hook
    task = _prepared()
    wt = Path(task["worktree_path"])
    _add_task(2, "Dona do billing", "billing/", state="mr_aberto")
    edit = lambda path, **extra: area_hook.decide(1, {
        "tool_name": "Edit", "tool_input": {"file_path": str(path)}, **extra})

    assert edit(wt / "auth" / "a.py") is None           # dentro da propria area
    reason = edit(wt / "billing" / "fatura.py")
    assert "reservado pela task #2 (Dona do billing)" in reason and "billing/fatura.py" in reason
    edit(wt / "billing" / "fatura.py")                  # o agente tenta de novo: um aviso so
    blocked = db.query("SELECT msg FROM event WHERE msg LIKE 'bloqueado:%'")
    assert [b["msg"] for b in blocked] == [
        "bloqueado: tentou alterar billing/fatura.py, reservado pela #2"]
    assert db.get_task(1)["alert"] is None              # nada foi invadido: nao pausa o projeto

    # de ninguem e fora do previsto: passa, e a area fica reservada na hora
    assert edit("docs/novo.md", cwd=str(wt)) is None    # caminho relativo ao cwd do agente
    assert db.query("SELECT origem FROM area WHERE task_id = 1 AND path = 'docs/novo.md'") == \
        [{"origem": "diff"}]
    with db.tx() as conn:
        db.set_state(conn, 2, "mergeada")               # a #2 terminou: o arquivo esta livre
    assert edit(wt / "billing" / "fatura.py") is None

    # repositorio principal, fora do worktree: nunca
    reason = edit(env["repo"] / "auth" / "a.py")
    assert "repositorio principal" in reason and "auth/a.py" in reason
    assert edit(env["tmp"] / "rascunho.txt") is None    # fora do projeto: nao e daqui
    assert area_hook.decide(1, {"tool_name": "Edit", "tool_input": {}}) is None


def test_area_hook_runs_as_the_command_the_agent_gets(env):
    task = _prepared()
    wt = Path(task["worktree_path"])
    _add_task(2, "Dona do billing", "billing/", state="executando")
    settings = json.loads(Path(runner.hook_settings(1)).read_text(encoding="utf-8"))
    entry = settings["hooks"]["PreToolUse"][0]
    assert entry["matcher"] == "Edit|Write|MultiEdit|NotebookEdit"
    command = entry["hooks"][0]["command"]
    assert "\\" not in command

    def run(path):
        payload = json.dumps({"tool_name": "Write", "tool_input": {"file_path": str(path)}})
        return subprocess.run(command, shell=True, input=payload, capture_output=True,
                              text=True, encoding="utf-8", errors="replace")

    denied = run(wt / "billing" / "x.py")
    assert denied.returncode == 2 and "reservado pela task #2" in denied.stderr
    assert run(wt / "auth" / "novo.py").returncode == 0
    broken = subprocess.run(command, shell=True, input="isto nao e json", capture_output=True,
                            text=True)
    assert broken.returncode == 0                       # hook com erro deixa passar


def test_agent_gets_the_hook_only_when_the_lock_is_on(env):
    calls = _scripted(env, [OK_REPLY], check=False)
    runner.start(1, "agente")
    wait_state(1, ("mr_aberto", "falhou"))
    argv = calls()[0]["argv"]
    assert Path(argv[argv.index("--settings") + 1]) == env["tmp"] / "hooks" / "1.json"
    _set_limits(trava_areas=False)
    with db.tx() as conn:
        db.set_state(conn, 1, "fila")
    runner.start(1, "agente")
    wait_state(1, ("mr_aberto", "falhou"))
    assert "--settings" not in calls()[1]["argv"]


def _failed(pipe_id, job="pytest"):
    return {"state": "aberto", "url": "http://gl/p/-/merge_requests/3",
            "pipeline": {"id": pipe_id, "status": "falhou", "url": "http://gl/p/-/pipelines/1",
                         "jobs": [{"id": pipe_id * 10, "name": job, "stage": "test",
                                   "url": "http://gl/j"}]}}


def test_pipeline_is_fixed_automatically_until_it_stops_progressing(env, monkeypatch):
    from fastapi.testclient import TestClient
    from app import hosts
    from app.main import app
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(env["tmp"] / "claude-home"))
    calls = _scripted(env, [OK_REPLY], check=False, pipeline_auto=True, pipeline_tentativas=3)
    runner.start(1, "agente")
    wait_state(1, ("mr_aberto", "falhou"))
    logs = {90: "assert 1 == 2 em 0.31s", 100: "KeyError: 'nome' em 0.44s",
            110: "KeyError: 'nome' em 12.07s"}
    monkeypatch.setattr(hosts.PlainHost, "job_log", lambda self, job, n=6000: logs[job["id"]])

    def pipeline_fails(pipe_id):
        cfg = config.load()
        pcfg = config.project(cfg, "proj")
        merge_watch._apply(db.get_task(1), _failed(pipe_id), cfg)
        merge_watch.auto_fix_pipeline(1, pcfg, hosts.for_project(pcfg, cfg), cfg)

    pipeline_fails(9)                                   # 1a falha: o agente e retomado sozinho
    _wait_run("correcao", 1)
    _wait_idle()
    assert "assert 1 == 2" in calls()[1]["stdin"] and runner.PIPELINE_FIX in calls()[1]["stdin"]
    task = db.get_task(1)
    assert task["state"] == "mr_aberto" and json.loads(task["pipe_auto"])["n"] == 1
    assert db.one("SELECT 1 AS x FROM event WHERE msg = "
                  "'correcao automatica do pipeline: tentativa 1 de 3'")

    pipeline_fails(10)                                  # falha diferente: tenta de novo
    _wait_run("correcao", 2)
    _wait_idle()
    assert len(calls()) == 3

    pipeline_fails(11)                                  # a mesma falha voltou: para
    pipeline_fails(11)
    assert len(calls()) == 3 and not runner.is_live(1)
    stopped = db.query("SELECT msg FROM event WHERE msg LIKE 'correcao automatica do pipeline parou%'")
    assert [s["msg"] for s in stopped] == [
        "correcao automatica do pipeline parou: a mesma falha voltou depois da correcao. "
        "Precisa de voce"]
    board = TestClient(app).get("/partials/board").text
    assert "correção automática parou: a mesma falha voltou" in board

    ok = dict(_failed(12), pipeline={"id": 12, "status": "passou", "url": None, "jobs": []})
    cfg = config.load()
    pcfg = config.project(cfg, "proj")
    merge_watch._apply(db.get_task(1), ok, cfg)
    merge_watch.auto_fix_pipeline(1, pcfg, hosts.for_project(pcfg, cfg), cfg)
    assert db.get_task(1)["pipe_auto"] is None          # passou: o contador zera


def test_automatic_pipeline_fix_respects_the_limits(env, monkeypatch):
    from app import hosts
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(env["tmp"] / "claude-home"))
    calls = _scripted(env, [OK_REPLY], check=False)     # pipeline_auto desligado (padrao)
    runner.start(1, "agente")
    wait_state(1, ("mr_aberto", "falhou"))
    logs = {90: "ImportError: modulo x", 100: "TypeError: None nao e iteravel"}
    monkeypatch.setattr(hosts.PlainHost, "job_log", lambda self, job, n=6000: logs[job["id"]])

    def pipeline_fails(pipe_id):
        cfg = config.load()
        pcfg = config.project(cfg, "proj")
        merge_watch._apply(db.get_task(1), _failed(pipe_id), cfg)
        merge_watch.auto_fix_pipeline(1, pcfg, hosts.for_project(pcfg, cfg), cfg)

    pipeline_fails(9)
    assert len(calls()) == 1 and db.get_task(1)["pipe_auto"] is None    # desligado: nada

    cfg = config.load()
    cfg["projetos"]["proj"].update(pipeline_auto=True, pipeline_tentativas=1)
    config.save(cfg)
    _add_task(7, "Ocupando a vaga", "z/", state="executando")
    _add_task(8, "Ocupando a outra", "y/", state="executando")
    pipeline_fails(9)
    assert len(calls()) == 1                            # sem vaga: espera o proximo ciclo
    with db.tx() as conn:
        db.set_state(conn, 7, "mergeada")
    pipeline_fails(9)
    _wait_run("correcao", 1)
    _wait_idle()
    assert len(calls()) == 2
    pipeline_fails(9)                                   # o mesmo pipeline nao dispara de novo
    assert len(calls()) == 2
    pipeline_fails(10)                                  # outra falha, mas o limite e 1
    assert len(calls()) == 2
    assert json.loads(db.get_task(1)["pipe_auto"])["parou"] == "ja foram 1 tentativa(s)"
