"""Fluxo completo do runner com git real (repo temporario) e um `claude` falso.

Cobre: worktree a partir de origin/<base>, leitura do stream-json, JSON final,
transicao executando -> mr_aberto, guarda de area e deteccao de merge (plain).
"""
import json
import subprocess
import sys
import textwrap
import time

import pytest

from app import config, db, gitutil, merge_watch, runner, scheduler

FAKE_CLAUDE = textwrap.dedent("""
    import json, subprocess, sys
    sys.stdin.read()
    def emit(ev): print(json.dumps(ev), flush=True)
    emit({"type": "system", "subtype": "init", "model": "fake"})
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
    moves = []
    monkeypatch.setattr(runner.op, "move",
                        lambda op_id, status: moves.append(status) or ("Novo", "Fulano"))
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
