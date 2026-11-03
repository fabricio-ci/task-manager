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
