"""Importa tasks abertas e dependencias do OpenProject para o banco local."""
from . import config, db, op

# Estados em que a task ja saiu das maos do OP-sync: nao sao rebaixados
# para 'fechada' se o card mudar de status por fora.
KEEP_STATES = ("executando", "aguardando", "mr_aberto", "mergeada")


def sync():
    """Sincroniza todos os projetos mapeados. Retorna um resumo para a UI."""
    cfg = config.load()
    done = _done_statuses(cfg)
    summary = {"novas": 0, "atualizadas": 0, "fechadas": 0, "erros": []}

    for key in cfg["projetos"]:
        try:
            wps = op.open_work_packages(key)
        except op.OpError as exc:
            summary["erros"].append(f"{key}: {exc}")
            continue
        _upsert_project(key, wps, summary, _fora_backlog(cfg))

    pending = db.query("SELECT op_id FROM task WHERE state NOT IN ('mergeada', 'fechada')")
    _sync_dependencies([t["op_id"] for t in pending], done, summary)
    with db.tx() as conn:
        db.log_event(conn, None, "info",
                     f"sync OpenProject: {summary['novas']} novas, "
                     f"{summary['atualizadas']} atualizadas, {summary['fechadas']} fechadas"
                     + (f"; erros: {'; '.join(summary['erros'])}" if summary["erros"] else ""))
    return summary


def _fora_backlog(cfg):
    return {s.casefold() for s in cfg["status"].get("fora_backlog") or []}


def _upsert_project(key, wps, summary, fora_backlog=frozenset()):
    seen = set()
    fora = {}   # op_id -> status do OP que tira a task do backlog
    with db.tx() as conn:
        next_pos = conn.execute("SELECT COALESCE(MAX(queue_pos), 0) + 1 FROM task").fetchone()[0]
        for wp in wps:
            wid = wp["id"]
            status = wp["_links"]["status"]["title"]
            if status.casefold() in fora_backlog:
                fora[wid] = status
                continue
            seen.add(wid)
            # sem pai o OP manda {"href": null}
            parent = wp["_links"].get("parent") or {}
            fields = {
                "project": key,
                "subject": wp["subject"],
                "description": (wp.get("description") or {}).get("raw") or "",
                "priority": wp["_links"]["priority"]["title"],
                "op_status": wp["_links"]["status"]["title"],
                "assignee": (wp["_links"].get("assignee") or {}).get("title") or "",
                "assignee_id": op.assignee_id(wp),
                "parent_id": op._href_id(parent) if parent.get("href") else None,
                "parent_subject": parent.get("title") or "",
            }
            cur = conn.execute("SELECT state FROM task WHERE op_id = ?", (wid,)).fetchone()
            if cur is None:
                conn.execute(
                    "INSERT INTO task (op_id, project, subject, description, priority, "
                    "op_status, assignee, assignee_id, parent_id, parent_subject, queue_pos, "
                    "state, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'backlog', ?, ?)",
                    (wid, *fields.values(), next_pos, db.now(), db.now()))
                next_pos += 1
                db.log_event(conn, wid, "info", "importada do OpenProject")
                summary["novas"] += 1
            else:
                if cur["state"] == "fechada":
                    fields["state"] = "backlog"  # reaberta no OP
                db.update_task(conn, wid, **fields)
                summary["atualizadas"] += 1

        # NOT IN (NULL) nunca e verdadeiro: sem tasks abertas, compara com -1
        placeholders = ",".join("?" * len(seen)) or "-1"
        gone = conn.execute(
            f"SELECT op_id FROM task WHERE project = ? AND op_id NOT IN ({placeholders}) "
            f"AND state NOT IN ('fechada', {','.join('?' * len(KEEP_STATES))})",
            (key, *seen, *KEEP_STATES)).fetchall()
        for row in gone:
            # fechada no OP sai do grupo; se era o lider, o proximo membro assume
            conn.execute("UPDATE task SET grupo_de = NULL WHERE op_id = ?", (row["op_id"],))
            db.promote_member(conn, row["op_id"])
            motivo = (f"status '{fora[row['op_id']]}' no OpenProject" if row["op_id"] in fora
                      else "fechada no OpenProject")
            db.set_state(conn, row["op_id"], "fechada", motivo)
            summary["fechadas"] += 1


def _done_statuses(cfg):
    """Status do OP que contam como dependencia cumprida (fora do Task Manager)."""
    return op.closed_statuses() | set(cfg["status"].get("liberam_dependentes") or [])


def _sync_dependencies(ids, done_statuses, summary):
    """Espelha as relacoes do OP das tasks `ids` na tabela dep."""
    for op_id in ids:
        try:
            preds = op.predecessors(op_id)
            rows = []
            for p in preds:
                satisfeito = 0
                if not db.get_task(p["id"]):
                    # fora do Task Manager: vale o status no OP
                    status = op.work_package(p["id"])["_links"]["status"]["title"]
                    satisfeito = int(status in done_statuses)
                rows.append((op_id, p["id"], p["rel_id"], p["subject"], satisfeito))
        except op.OpError as exc:
            summary["erros"].append(f"relacoes #{op_id}: {exc}")
            continue
        with db.tx() as conn:
            conn.execute("DELETE FROM dep WHERE task_id = ?", (op_id,))
            conn.executemany("INSERT OR REPLACE INTO dep (task_id, depende_de, rel_id, "
                             "subject, satisfeito_op) VALUES (?, ?, ?, ?, ?)", rows)


def refresh_dependencies(op_id):
    """Ressincroniza as dependencias de uma task (apos criar/remover pela UI)."""
    summary = {"erros": []}
    _sync_dependencies([op_id], _done_statuses(config.load()), summary)
    if summary["erros"]:
        raise op.OpError(summary["erros"][0])
