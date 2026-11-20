"""Console: retrato das tasks no prompt, turno com um `claude` falso e acoes propostas."""
import json
import sys
import textwrap
import time

import pytest

from app import config, console, db, scheduler

# Le o prompt, grava os argumentos e devolve uma resposta com acoes propostas.
FAKE_CLAUDE = textwrap.dedent("""
    import json, os, sys
    prompt = sys.stdin.read()
    with open(os.environ["FAKE_CALLS"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"args": sys.argv[1:], "prompt": prompt}) + "\\n")
    def emit(ev): print(json.dumps(ev), flush=True)
    emit({"type": "system", "subtype": "init", "model": "fake"})
    emit({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Grep", "input": {"pattern": "auth"}}]}})
    out = {"resposta": "Agrupe **#1** e #2: mexem em `auth/`.",
           "acoes": [{"tipo": "agrupar", "ids": [1, 2], "motivo": "mesma area"},
                     {"tipo": "priorizar", "ids": [3, 1], "motivo": "#3 destrava"},
                     {"tipo": "inventada", "ids": [1]}]}
    emit({"type": "result", "subtype": "success", "session_id": "sess-1",
          "structured_output": out, "result": json.dumps(out), "total_cost_usd": 0.02})
""")


@pytest.fixture
def env(tmp_path, monkeypatch):
    fake = tmp_path / "fake_claude.py"
    fake.write_text(FAKE_CLAUDE)
    if sys.platform == "win32":
        launcher = tmp_path / "claude.cmd"
        launcher.write_text(f'@"{sys.executable}" "{fake}" %*\n')
    else:
        launcher = tmp_path / "claude"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n')
        launcher.chmod(0o755)
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("CLAUDE_BIN", str(launcher))
    monkeypatch.setenv("FAKE_CALLS", str(calls))

    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "tm.toml")
    cfg = config.load()
    cfg["projetos"]["proj"] = {"path": str(repo), "base": "main", "host": "plain"}
    config.save(cfg)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "tm.db")
    monkeypatch.setattr(console, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(scheduler, "priority_ranks", lambda: scheduler.DEFAULT_RANKS)
    db.init()
    with db.tx() as conn:
        for op_id, state, pos, area in ((1, "fila", 1, "auth/"), (2, "backlog", 0, "auth/api/"),
                                        (3, "fila", 2, "front/"), (4, "mergeada", 0, "x/")):
            conn.execute("INSERT INTO task (op_id, project, subject, description, state, "
                         "queue_pos, areas_status) VALUES (?, 'proj', ?, ?, ?, ?, 'ok')",
                         (op_id, f"Task {op_id}", f"descricao da {op_id}", state, pos))
            conn.execute("INSERT INTO area (task_id, path, origem) VALUES (?, ?, 'claude')",
                         (op_id, area))
        conn.execute("INSERT INTO dep (task_id, depende_de) VALUES (3, 99)")
    return {"calls": calls, "repo": repo}


def wait_idle(chat_id, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        if not console.is_busy(chat_id):
            return
        time.sleep(0.2)
    raise AssertionError("o turno nao terminou")


def calls(env):
    return [json.loads(l) for l in env["calls"].read_text(encoding="utf-8").splitlines()]


def test_snapshot_lists_open_tasks_with_context(env):
    text = console.snapshot("proj")
    assert "Ordem da fila: #1, #3" in text
    assert "### #2 [proj] Task 2" in text and "areas: auth/api/" in text
    assert "depende de: #99 (fora do Task Manager)" in text
    assert "descricao da 1" in text
    assert "#4" not in text                              # mergeada fica de fora
    assert "descricao:" not in console.snapshot("proj", with_description=False)
    assert "nenhuma task" in console.snapshot("outro")


def test_turn_stores_answer_actions_and_resumes_session(env):
    chat_id = console.create("proj")
    console.send(chat_id, "quais posso agrupar?")
    wait_idle(chat_id)
    msgs = console.messages(chat_id)
    assert [m["role"] for m in msgs] == ["user", "assistant"], msgs
    answer = msgs[1]
    assert "#1" in answer["text"] and answer["cost_usd"] == 0.02
    assert [a["tipo"] for a in answer["acoes"]] == ["agrupar", "priorizar"]  # invalida cai
    chat = console.get(chat_id)
    assert chat["session_id"] == "sess-1" and chat["title"] == "quais posso agrupar?"

    first = calls(env)[0]
    assert "--resume" not in first["args"]
    assert "Edit,Write,Bash,PowerShell,NotebookEdit" in first["args"]
    assert "Voce NAO altera nada" in first["prompt"] and "descricao da 2" in first["prompt"]

    console.send(chat_id, "e agora?")
    wait_idle(chat_id)
    second = calls(env)[1]
    assert second["args"][second["args"].index("--resume") + 1] == "sess-1"
    assert "Voce NAO altera nada" not in second["prompt"]      # instrucoes so no 1o turno
    assert "Ordem da fila" in second["prompt"]                 # estado sempre atualizado


def test_apply_actions(env):
    chat_id = console.create("proj")
    console.send(chat_id, "agrupa")
    wait_idle(chat_id)
    msg = console.messages(chat_id)[1]

    console.apply(msg["id"], 0)                 # agrupar #1 e #2: #1 (na fila) lidera
    assert db.lead_of(2) == 1 and db.get_task(2)["state"] == "fila"
    console.apply(msg["id"], 1)                 # priorizar #3 antes de #1
    fila = [t["op_id"] for t in db.query(
        "SELECT op_id FROM task WHERE state = 'fila' AND grupo_de IS NULL ORDER BY queue_pos")]
    assert fila == [3, 1]
    acoes = console.messages(chat_id)[1]["acoes"]
    assert [a["status"] for a in acoes] == ["aplicada", "aplicada"]
    assert console.apply(msg["id"], 0)["status"] == "aplicada"    # idempotente


def test_apply_reports_rule_errors(env):
    chat_id = console.create("proj")
    with db.tx() as conn:
        cur = conn.execute("INSERT INTO chat_msg (chat_id, at, role, text, acoes) VALUES "
                           "(?, ?, 'assistant', 'x', ?)", (chat_id, db.now(), json.dumps([
                               {"tipo": "agrupar", "ids": [1, 4]},
                               {"tipo": "fila", "ids": [77]}])))
        msg_id = cur.lastrowid
    console.apply_all(msg_id)
    acoes = console.messages(chat_id)[0]["acoes"]
    assert acoes[0]["status"] == "erro" and "mergeada" in acoes[0]["erro"]
    assert acoes[1]["status"] == "erro" and "#77" in acoes[1]["erro"]
    assert db.lead_of(1) == 1


def test_console_pages(env):
    from fastapi.testclient import TestClient
    from app.main import app
    client = TestClient(app)              # sem `with`: nao sobe os loops
    assert "Converse com as suas tasks" in client.get("/console").text
    r = client.post("/console/nova", data={"projeto": "proj"}, follow_redirects=False)
    chat_url = r.headers["location"]
    client.post(chat_url + "/msg", data={"texto": "agrupa"}, follow_redirects=False)
    chat_id = int(chat_url.rsplit("/", 1)[1])
    wait_idle(chat_id)
    html = client.get(chat_url).text
    assert '<b><a href="/task/1">#1</a></b>' in html
    assert '<a href="/task/2">#2</a>' in html and "<code>auth/</code>" in html
    assert "Agrupar: #1 #2" in html and "Aplicar todas" in html
    msg_id = console.messages(chat_id)[1]["id"]
    client.post(f"{chat_url}/acao/{msg_id}", follow_redirects=False)
    assert db.lead_of(2) == 1
    assert "aplicada" in client.get(chat_url).text


def test_snapshot_explains_failures(env):
    with db.tx() as conn:
        db.set_state(conn, 3, "falhou", "falha ao criar worktree: git fetch sem rede",
                     last_error="sem rede")
        db.set_state(conn, 3, "fila", "devolvida para a fila", last_error=None)
        conn.execute("INSERT INTO run (task_id, kind, started_at, exit_code, log_path, result) "
                     "VALUES (3, 'agente', '2026-01-01T10:00:00', 1, 'logs/3-1.jsonl', ?)",
                     (json.dumps({"status": "falhou", "resumo": "testes quebraram"}),))
    text = console.snapshot("proj")
    block = text[text.index("### #3"):]
    assert "git fetch sem rede" in block           # o motivo sobrevive ao last_error limpo
    assert "ultima execucao: agente" in block and "testes quebraram" in block
    assert "logs/3-1.jsonl" in block


def test_progress_phases():
    assert console.progress({"type": "system", "subtype": "init"})[0] == \
        "lendo o retrato das tasks"
    fase, lines = console.progress({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Vou olhar o log."},
        {"type": "tool_use", "name": "Read", "input": {"file_path": "a/b.py"}}]}})
    assert fase == "usando Read" and lines == ["Vou olhar o log.", "› Read: a/b.py"]
    assert console.progress({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "StructuredOutput", "input": {}}]}}) == \
        ("escrevendo a resposta", [])
    assert console.progress({"type": "system", "subtype": "permission_denied",
                             "message": "texto"}) == (None, [])


def test_stream_sends_phases_and_steps(env):
    from fastapi.testclient import TestClient
    from app.main import app
    chat_id = console.create("proj")
    console.send(chat_id, "agrupa")
    body = TestClient(app).get(f"/console/{chat_id}/stream").text   # le ate o fim do turno
    assert "event: fase\ndata: iniciando o agente" in body
    assert "data: › Grep: auth" in body and "event: fim" in body


def test_app_js_is_valid():
    import shutil
    import subprocess
    from pathlib import Path
    node = shutil.which("node")
    if not node:
        pytest.skip("node nao instalado")
    js = Path(__file__).resolve().parent.parent / "app" / "static" / "app.js"
    proc = subprocess.run([node, "--check", str(js)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
