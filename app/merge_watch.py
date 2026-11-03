"""Acompanha o MR/PR das tasks ate o merge.

Olha as tasks com MR aberto e tambem as 'executando' que nao tem agente vivo
neste processo (disparadas para o terminal, ou app reiniciado no meio): quando
o MR aparece, elas passam para 'mr_aberto' sozinhas. Num grupo so o lider e
consultado; o estado dele e espelhado nos membros.
"""
from . import config, db, hosts, runner


def check():
    cfg = config.load()
    tasks = db.query("SELECT * FROM task WHERE branch IS NOT NULL "
                     "AND state IN ('executando', 'mr_aberto') AND grupo_de IS NULL")
    for t in tasks:
        if t["state"] == "executando" and runner.is_live(t["op_id"]):
            continue
        pcfg = config.project(cfg, t["project"])
        if not pcfg or not pcfg["path"]:
            continue
        st = hosts.for_project(pcfg, cfg).mr_status(t["branch"], t["mr_url"])
        _apply(t, st, cfg)


def _apply(task, st, cfg):
    op_id, url = task["op_id"], st.get("url") or task["mr_url"]
    moved_to_review = False
    with db.tx() as conn:
        if st["state"] == "mergeado":
            db.set_state(conn, op_id, "mergeada", "MR mergeado", mr_url=url,
                         merged_at=db.now(), alert=None)
        elif st["state"] == "fechado":
            db.set_state(conn, op_id, "falhou", "MR fechado sem merge", mr_url=url,
                         last_error="MR fechado sem merge")
        elif st["state"] == "aberto" and task["state"] == "executando":
            db.set_state(conn, op_id, "mr_aberto", "MR detectado", mr_url=url)
            moved_to_review = True
        elif url != task["mr_url"]:
            db.update_task(conn, op_id, mr_url=url)
    if moved_to_review and task["op_status"] != cfg["status"]["desenvolvido"]:
        runner.move_op(op_id, cfg["status"]["desenvolvido"])
