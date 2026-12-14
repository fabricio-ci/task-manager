"""Acoes sobre as tasks usadas pelas rotas do quadro e pelo console.

Acoes de fila/execucao de um membro de grupo valem para o grupo: vao para o lider.
Erros de regra sobem como db.GroupError / op.OpError / ValueError; quem chama decide
como mostrar.
"""
from . import db, op, op_sync, scheduler, users


def queue(op_id):
    op_id = db.lead_of(op_id)
    ranks = scheduler.priority_ranks()      # fora da transacao: pode chamar o OP
    who = users.current()       # a estimativa de areas roda com o Claude de quem pos na fila
    with db.tx() as conn:
        db.set_state(conn, op_id, "fila", queue_pos=scheduler.queue_pos_for(conn, op_id, ranks),
                     **({"queued_by": who["op_user_id"]} if who else {}))
    scheduler.evaluate()
    scheduler.kick("areas")
    scheduler.kick("dispatch")


def backlog(op_id):
    task = db.get_task(db.lead_of(op_id))
    if not task or task["state"] not in ("fila", "falhou"):
        raise ValueError(f"#{op_id} esta em '{task['state'] if task else '?'}': "
                         "so volta ao backlog da fila ou de falhou")
    with db.tx() as conn:
        db.set_state(conn, task["op_id"], "backlog", block_reason=None)


def group(ids):
    """Agrupa as tasks. Lider: a primeira da fila (senao, a primeira). Devolve o lider."""
    tasks = [t for t in (db.get_task(i) for i in ids) if t]
    if len(tasks) < 2:
        raise db.GroupError("precisa de 2 ou mais tasks do Task Manager para agrupar")
    tasks.sort(key=lambda t: (t["state"] != "fila", t["queue_pos"], t["op_id"]))
    lead_id = tasks[0]["grupo_de"] or tasks[0]["op_id"]
    with db.tx() as conn:
        for t in tasks[1:]:
            if (t["grupo_de"] or t["op_id"]) != lead_id:
                db.join_group(conn, t["op_id"], lead_id)
    _after_group_change()
    return lead_id


def join(op_id, other_id):
    with db.tx() as conn:
        db.join_group(conn, op_id, other_id)
    _after_group_change()


def ungroup(op_id):
    with db.tx() as conn:
        db.leave_group(conn, op_id)
    scheduler.evaluate()
    scheduler.kick("dispatch")


def _after_group_change():
    scheduler.evaluate()
    scheduler.kick("areas")
    scheduler.kick("dispatch")


def add_dependency(op_id, depende_de):
    op.add_dependency(op_id, depende_de)
    op_sync.refresh_dependencies(op_id)
    with db.tx() as conn:
        db.log_event(conn, op_id, "info", f"dependencia criada no OpenProject: segue #{depende_de}")
    scheduler.evaluate()


def reorder(ids):
    """Fila inteira na ordem dada."""
    with db.tx() as conn:
        for pos, op_id in enumerate(ids):
            conn.execute("UPDATE task SET queue_pos = ? WHERE op_id = ?", (pos + 1, op_id))
    scheduler.evaluate()
    scheduler.kick("dispatch")


def prioritize(ids):
    """Reordena so as tasks dadas (lideres em fila), nas posicoes que elas ja ocupam."""
    leads = []
    for i in ids:
        lead = db.lead_of(i)
        if lead not in leads:
            leads.append(lead)
    tasks = [db.get_task(i) for i in leads]
    fora = [f"#{t['op_id']}" for t in tasks if t and t["state"] != "fila"]
    if fora or None in tasks:
        raise ValueError("so reordeno tasks que estao na fila" +
                         (f" (fora: {', '.join(fora)})" if fora else ""))
    slots = sorted(t["queue_pos"] for t in tasks)
    with db.tx() as conn:
        for op_id, pos in zip(leads, slots):
            conn.execute("UPDATE task SET queue_pos = ? WHERE op_id = ?", (pos, op_id))
        db.log_event(conn, None, "info",
                     "fila reordenada: " + " > ".join(f"#{i}" for i in leads))
    scheduler.evaluate()
    scheduler.kick("dispatch")
