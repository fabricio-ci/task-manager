import tomllib

import pytest

from app import areas, claude_cli, config, scheduler
from app.hosts import clean_title, mr_body, mr_title


@pytest.mark.parametrize("a, b, expected", [
    ("auth/", "auth/api/v1/", True),
    ("auth", "auth2/", False),
    ("front/src/App.tsx", "front/", True),
    ("front/src/", "backend/", False),
    ("*", "qualquer/coisa", True),
    ("./auth\\core", "/auth/core/x.py", True),
])
def test_overlap(a, b, expected):
    assert areas.overlap(a, b) is expected
    assert areas.overlap(b, a) is expected


def test_covered_only_by_containing_area():
    assert areas.covered("auth/api/x.py", ["auth/"])
    assert not areas.covered("auth/", ["auth/api/"])   # area mais especifica nao cobre a pasta
    assert areas.covered("qualquer.py", ["*"])


def _task(op_id=1, project="p", areas_status="ok"):
    return {"op_id": op_id, "project": project, "areas_status": areas_status}


def test_block_reason_rules():
    t = _task()
    assert scheduler.block_reason(t, ["a/"], [], {}, {}, mapped=False) == \
        "projeto sem repo configurado"
    assert scheduler.block_reason(t, [], [], {}, {}, True) == "aguardando areas"

    dep = {"depende_de": 7, "satisfeito_op": 0}
    assert scheduler.block_reason(t, ["a/"], [dep], {7: "mr_aberto"}, {}, True) == "aguarda #7"
    assert scheduler.block_reason(t, ["a/"], [dep], {7: "mergeada"}, {}, True) is None
    # fora do Task Manager: vale o status do OP
    assert scheduler.block_reason(t, ["a/"], [dep], {}, {}, True) == "aguarda #7"
    assert scheduler.block_reason(t, ["a/"], [{**dep, "satisfeito_op": 1}], {}, {}, True) is None

    active = {9: ("p", ["a/b/"]), 10: ("outro", ["a/"])}
    assert scheduler.block_reason(t, ["a/"], [], {}, active, True) == "conflito em a/ com #9"
    assert scheduler.block_reason(t, ["c/"], [], {}, active, True) is None


def test_extract_json_takes_last_object():
    text = 'feito\n{"x": 1}\nmais texto\n{"status": "ok", "mr_url": null, "resumo": "r"}'
    assert claude_cli.extract_json(text)["status"] == "ok"
    assert claude_cli.extract_json("```json\n{\"status\": \"falhou\"}\n```")["status"] == "falhou"
    assert claude_cli.extract_json("sem json") is None


def test_find_mr_url():
    text = "remote: http://10.0.0.1/g/r/-/merge_requests/42 \n https://github.com/o/r/pull/7"
    assert claude_cli.find_mr_url(text) == "https://github.com/o/r/pull/7"


def test_toml_roundtrip():
    cfg = config._merge(config.DEFAULTS, {"projetos": {"meu-proj": {
        "path": "C:/x/y", "allowed_tools": ["Bash(git:*)", "Read"]}}})
    assert tomllib.loads(config.dump_toml(cfg)) == cfg


def test_clean_title():
    assert clean_title('#1 "a"\nb') == "#1 'a' b"


def test_mr_title_lists_group():
    tasks = [{"op_id": 1, "subject": "Login"}, {"op_id": 2, "subject": "Logout"}]
    assert mr_title(tasks) == "#1 #2 Login"
    assert mr_body(tasks) == "Tasks OpenProject #1, #2"
    assert mr_body(tasks[:1]) == "Task OpenProject #1"


def test_insert_pos_by_priority():
    # fila: Alta(1), Normal(2), Normal(3), Baixa(4)
    queue = [(1, 3), (2, 2), (3, 2), (4, 1)]
    assert scheduler.insert_pos(3, queue) == 1.5     # Alta: depois da outra Alta
    assert scheduler.insert_pos(2, queue) == 3.5     # Normal: depois das Normais
    assert scheduler.insert_pos(1, queue) == 5       # Baixa: no fim
    assert scheduler.insert_pos(4, queue) == 0       # Imediata: na frente de todas
    assert scheduler.insert_pos(2, []) == 1
    assert scheduler.priority_rank("Desconhecida", scheduler.DEFAULT_RANKS) == 2


def test_external_area_never_conflicts():
    vault = "C:/Desenvolvimento/brain-xsecurity-vault/xsecurity/10-projects/orq/"
    assert areas.is_external(vault) and not areas.is_external("backend/app/")
    assert not areas.overlap(vault, vault)
    assert not areas.overlap(vault, "*")
    t = {"op_id": 1, "project": "p", "areas_status": "ok"}
    active = {9: ("p", [vault])}
    assert scheduler.block_reason(t, [vault, "backend/"], [], {}, active, True) is None


def test_gitlab_finds_mr_url_from_refs_without_token(tmp_path, monkeypatch):
    from app import gitutil
    from app.hosts.gitlab import GitLabHost

    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    gitutil.run(["git", "init", "--bare", "-b", "main", str(origin)])
    gitutil.run(["git", "clone", str(origin), str(repo)])
    g = lambda *a: gitutil.git(str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a)
    g("commit", "--allow-empty", "-m", "base")
    g("push", "origin", "HEAD:main")
    g("checkout", "-b", "feat/1")
    g("commit", "--allow-empty", "-m", "feat")
    g("push", "origin", "feat/1", "feat/1:refs/merge-requests/7/head")

    host = GitLabHost({"path": str(repo), "base": "main", "remote_project": "grp/proj"},
                      {"hosts": {"gitlab": {"url": "http://gl.local/"}}})
    url = "http://gl.local/grp/proj/-/merge_requests/7"
    assert host.mr_status("feat/1") == {"state": "aberto", "url": url}
    assert "sem token" in host.api_error        # a tela avisa: pipeline nao monitorado

    # mergeado e branch remoto apagado: a URL do MR ainda permite detectar o merge
    g("push", "origin", "feat/1:main", ":feat/1")
    assert host.mr_status("feat/1") == {"state": "mergeado", "url": url}


def test_gitlab_reports_failed_pipeline_jobs(monkeypatch):
    from app.hosts.gitlab import GitLabHost

    def api(self, path, raw=False):
        if path.startswith("merge_requests?"):
            return [{"iid": 5, "state": "opened", "web_url": "http://gl/p/-/merge_requests/5"}]
        if path == "merge_requests/5":
            return {"head_pipeline": {"id": 9, "status": "failed", "web_url": "http://gl/pipe/9"}}
        if path.startswith("pipelines/9/jobs"):
            return [{"id": 1, "name": "lint", "stage": "check", "web_url": "u1",
                     "allow_failure": True},
                    {"id": 2, "name": "pytest", "stage": "test", "web_url": "u2",
                     "allow_failure": False}]
        if path == "jobs/2/trace":
            return ("section_start:1:step\r\x1b[0K\x1b[31;1mFAILED\x1b[0m test_x\n"
                    "2026-11-19T20:58:39.879197Z 00O boom\n")
        raise AssertionError(path)

    monkeypatch.setattr(GitLabHost, "_api", api)
    host = GitLabHost({"path": ".", "base": "main", "remote_project": "g/p"}, {"hosts": {}})
    st = host.mr_status("feat/1")
    assert st["state"] == "aberto"
    assert st["pipeline"] == {"id": 9, "status": "falhou", "url": "http://gl/pipe/9",
                              "jobs": [{"id": 2, "name": "pytest", "stage": "test", "url": "u2"}]}
    assert host.job_log(st["pipeline"]["jobs"][0]) == "FAILED test_x\nboom"


def test_github_checks_become_pipeline():
    from app.hosts.github import checks_pipeline

    ok = {"name": "build", "status": "COMPLETED", "conclusion": "SUCCESS"}
    bad = {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "FAILURE",
           "detailsUrl": "u"}
    assert checks_pipeline([], "pr") is None
    assert checks_pipeline([ok], "pr")["status"] == "passou"
    assert checks_pipeline([ok, {"name": "x", "status": "IN_PROGRESS", "conclusion": ""}],
                           "pr")["status"] == "rodando"
    pipe = checks_pipeline([ok, bad, {"context": "legado", "state": "ERROR"}], "pr")
    assert pipe["status"] == "falhou" and pipe["url"] == "pr/checks"
    assert [j["name"] for j in pipe["jobs"]] == ["test", "legado"]


def test_costs_summary():
    from datetime import datetime
    from app import costs
    now = datetime(2026, 11, 19, 12, 0)                 # quinta; a semana comeca em 16/11
    run = lambda tid, kind, when, cost, project="a": {
        "task_id": tid, "kind": kind, "started_at": when, "cost_usd": cost, "project": project,
        "subject": f"T{tid}", "state": "mr_aberto"}
    runs = [run(1, "agente", "2026-11-18T10:00:00", 3.0), run(1, "correcao", "2026-11-18T11:00:00", 1.0),
            run(2, "agente", "2026-11-10T10:00:00", 2.0), run(3, "areas", "2026-09-01T10:00:00", 0.5, "b")]
    chats = [{"started_at": "2026-11-19T09:00:00", "cost_usd": 0.25, "project": None}]
    s = costs.summary(runs, chats, now=now)
    assert s["total"] == {"custo": 6.75, "execucoes": 5}
    assert s["d7"]["custo"] == 4.25 and s["d30"]["custo"] == 6.25
    assert [(p["projeto"], p["custo"], p["tasks"]) for p in s["projetos"]] == [
        ("a", 6.0, 2), ("b", 0.5, 1), ("(console, todos os projetos)", 0.25, 0)]
    assert s["projetos"][0]["media_task"] == 3.0 and s["projetos"][2]["media_task"] is None
    assert [(w["inicio"], w["custo"], w["tasks"]) for w in s["semanas"][:2]] == [
        ("2026-11-16", 4.25, 1), ("2026-11-09", 2.0, 1)]
    assert [(t["op_id"], t["custo"], t["execucoes"]) for t in s["tasks"]] == [
        (1, 4.0, 2), (2, 2.0, 1), (3, 0.5, 1)]
    assert {k["tipo"]: k["execucoes"] for k in s["tipos"]} == {
        "implementar": 2, "pedidos e correções": 1, "estimar áreas": 1, "console": 1}


def test_review_parse_recomputes_the_verdict_from_the_findings():
    import json
    from app import review
    out = lambda data: json.dumps({"type": "result", "structured_output": data,
                                   "total_cost_usd": 0.3})
    minor = {"gravidade": "menor", "descricao": "nome confuso", "evidencia": "a.py:1"}
    unproven = {"gravidade": "critico", "descricao": "acho que quebra", "evidencia": " "}
    serious = {"gravidade": "importante", "arquivo": "a.py", "descricao": "requisito ausente",
               "evidencia": "a.py:9"}
    # "corrigir" so com achado menor ou sem evidencia nao devolve a task
    got, cost = review.parse(out({"veredito": "corrigir", "resumo": "x",
                                  "achados": [minor, unproven]}))
    assert cost == 0.3 and got["veredito"] == "aprovar" and got["achados"] == [
        dict(minor, arquivo="")]
    # "aprovar" com achado grave provado vira "corrigir", e o grave vem primeiro
    got, _ = review.parse(out({"veredito": "aprovar", "resumo": "", "achados": [minor, serious]}))
    assert got["veredito"] == "corrigir" and got["achados"][0]["descricao"] == "requisito ausente"
    assert review.parse("nao e json") == (None, None)
    assert review.parse(out({"veredito": "talvez"})) == (None, 0.3)
    prompt = review.fix_prompt({"branch": "feat/1-x"}, got)
    assert "[importante] (a.py) requisito ausente" in prompt and "Achados menores" in prompt
