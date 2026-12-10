from app import db, op_sync


def wp(op_id, status):
    return {"id": op_id, "subject": f"t{op_id}", "description": {"raw": ""},
            "_links": {"priority": {"title": "Normal"}, "status": {"title": status},
                       "assignee": None}}


def test_pai_da_hierarquia_do_op(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "tm.db")
    db.init()
    summary = {"novas": 0, "atualizadas": 0, "fechadas": 0, "erros": []}
    filha, orfa = wp(2, "Novo"), wp(3, "Novo")
    filha["_links"]["parent"] = {"href": "/api/v3/work_packages/1", "title": "t1"}
    orfa["_links"]["parent"] = {"href": None}

    op_sync._upsert_project("p", [wp(1, "Novo"), filha, orfa], summary)
    assert (db.get_task(2)["parent_id"], db.get_task(2)["parent_subject"]) == (1, "t1")
    assert db.get_task(3)["parent_id"] is None
    assert db.get_task(1)["parent_id"] is None

    # tirada do pai no OP: o vinculo some no proximo sync
    filha["_links"]["parent"] = {"href": None}
    op_sync._upsert_project("p", [wp(1, "Novo"), filha, orfa], summary)
    assert db.get_task(2)["parent_id"] is None


def test_status_fora_backlog_nao_entra_e_sai(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "tm.db")
    db.init()
    fora = op_sync._fora_backlog({"status": {"fora_backlog": ["Desenvolvido", "Testado"]}})
    summary = {"novas": 0, "atualizadas": 0, "fechadas": 0, "erros": []}

    op_sync._upsert_project("p", [wp(1, "Novo"), wp(2, "testado")], summary, fora)
    assert db.get_task(1)["state"] == "backlog"
    assert db.get_task(2) is None

    # card movido para Desenvolvido por fora: sai do backlog
    op_sync._upsert_project("p", [wp(1, "Desenvolvido")], summary, fora)
    assert db.get_task(1)["state"] == "fechada"

    # voltou para um status de trabalho: reaparece no backlog
    op_sync._upsert_project("p", [wp(1, "Em andamento")], summary, fora)
    assert db.get_task(1)["state"] == "backlog"
