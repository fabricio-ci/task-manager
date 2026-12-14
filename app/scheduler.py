"""Regra de liberacao da fila e loops em background.

Uma task em 'fila' esta liberada quando: o projeto tem repo configurado, as
areas estao definidas, todas as dependencias foram mergeadas/fechadas e
nenhuma area conflita com uma task ativa (executando ou MR aberto) do mesmo
projeto. A area so volta a ficar livre depois do merge, porque antes disso o
codigo ainda nao esta na branch base.

Um grupo (tasks no mesmo branch/MR) e avaliado pelo lider como uma unidade:
areas e dependencias sao a uniao das dos membros, e dependencia entre tasks do
proprio grupo nao bloqueia.
"""
import logging
import threading

from . import areas, config, db, merge_watch, op, op_sync, runner, users

log = logging.getLogger("task-manager")

DONE_STATES = ("mergeada", "fechada")


# Usado se o OpenProject nao responder; prioridade desconhecida conta como Normal.
DEFAULT_RANKS = {"Baixa": 1, "Normal": 2, "Alta": 3, "Imediata": 4}


def priority_ranks():
    try:
        return op.priority_ranks()
    except op.OpError:
        return DEFAULT_RANKS


def priority_rank(priority, ranks):
    return ranks.get(priority, ranks.get("Normal", 2))


def insert_pos(rank, queue):
    """Posicao de quem entra na fila: logo apos a ultima de prioridade >= `rank`.

    `queue` = [(queue_pos, rank)] na ordem da fila. Funcao pura, coberta por testes."""
    if not queue:
        return 1
    after = [i for i, (_pos, r) in enumerate(queue) if r >= rank]
    if not after:
        return queue[0][0] - 1
    i = after[-1]
    if i == len(queue) - 1:
        return queue[i][0] + 1
    return (queue[i][0] + queue[i + 1][0]) / 2


def queue_pos_for(conn, lead_id, ranks=None):
    """Onde o grupo de `lead_id` entra na fila; o grupo vale a maior prioridade dele."""
    ranks = ranks or priority_ranks()
    ids = db.group_ids(conn, lead_id)
    rank = max(priority_rank(r["priority"], ranks) for r in conn.execute(
        f"SELECT priority FROM task WHERE op_id IN ({','.join('?' * len(ids))})", ids))
    queue = []
    for t in conn.execute("SELECT op_id, queue_pos, priority FROM task WHERE state = 'fila' "
                          "AND grupo_de IS NULL AND op_id != ? ORDER BY queue_pos", (lead_id,)):
        members = db.group_ids(conn, t["op_id"])
        prios = [r["priority"] for r in conn.execute(
            f"SELECT priority FROM task WHERE op_id IN ({','.join('?' * len(members))})",
            members)]
        queue.append((t["queue_pos"], max(priority_rank(p, ranks) for p in prios)))
    return insert_pos(rank, queue)


def effective_mode(task, cfg):
    return task.get("dispatch_mode") or cfg["modo_padrao"]


def dep_satisfied(dep, states):
    state = states.get(dep["depende_de"])
    if state is None:
        return bool(dep["satisfeito_op"])
    return state in DONE_STATES


def block_reason(task, task_areas, deps, states, active, mapped):
    """Motivo de bloqueio ou None (liberada). Funcao pura, coberta por testes.

    `active` = {op_id: (project, [areas])} das tasks executando/MR aberto."""
    if not mapped:
        return "projeto sem repo configurado"
    if task["areas_status"] == "erro" and not task_areas:
        return "estimativa de areas falhou: defina as areas manualmente"
    if not task_areas:
        return "aguardando areas"
    pending = [d["depende_de"] for d in deps if not dep_satisfied(d, states)]
    if pending:
        return "aguarda " + ", ".join(f"#{p}" for p in pending)
    for other_id, (project, other_areas) in active.items():
        if other_id == task["op_id"] or project != task["project"]:
            continue
        hits = areas.conflicts(task_areas, other_areas)
        if hits:
            return f"conflito em {hits[0][0]} com #{other_id}"
    return None


def evaluate():
    """Recalcula o bloqueio das tasks em fila. Retorna as liberadas, na ordem da fila.

    So lideres/avulsas entram: o membro de um grupo sai junto com o lider."""
    cfg = config.load()
    liberadas = []
    with db.tx() as conn:
        all_tasks = [dict(r) for r in conn.execute("SELECT * FROM task ORDER BY queue_pos")]
        states = {t["op_id"]: t["state"] for t in all_tasks}
        task_areas = {t["op_id"]: db.areas_of(conn, t["op_id"]) for t in all_tasks
                      if t["state"] not in DONE_STATES}
        groups = {}
        for t in all_tasks:
            if t["grupo_de"]:
                groups.setdefault(t["grupo_de"], []).append(t["op_id"])

        def union_areas(lead_id):
            out = []
            for gid in (lead_id, *groups.get(lead_id, [])):
                out += [a for a in task_areas.get(gid, []) if a not in out]
            return out

        active = {t["op_id"]: (t["project"], union_areas(t["op_id"]))
                  for t in all_tasks if t["state"] in db.ACTIVE_STATES and not t["grupo_de"]}
        for t in all_tasks:
            if t["state"] != "fila" or t["grupo_de"]:
                continue
            members = groups.get(t["op_id"], [])
            ids = {t["op_id"], *members}
            deps = [dict(r) for r in conn.execute(
                f"SELECT * FROM dep WHERE task_id IN ({','.join('?' * len(ids))})", tuple(ids))]
            deps = [d for d in deps if d["depende_de"] not in ids]
            reason = next((f"aguardando areas de #{m}" for m in members if not task_areas.get(m)),
                          None)
            reason = reason or block_reason(t, union_areas(t["op_id"]), deps, states, active,
                                            t["project"] in cfg["projetos"])
            if reason != t["block_reason"]:
                db.update_task(conn, t["op_id"], block_reason=reason)
                db.log_event(conn, t["op_id"], "info",
                             f"bloqueada: {reason}" if reason else "liberada")
            if reason is None:
                liberadas.append(t)
    return liberadas


def project_paused(project):
    """Dispatch automatico pausa no projeto enquanto houver alerta em task ativa."""
    return db.one("SELECT 1 AS x FROM task WHERE project = ? AND alert IS NOT NULL "
                  f"AND state IN {db.ACTIVE_STATES}", (project,)) is not None


def auto_owner(task, cfg, busy):
    """Em nome de quem o disparo automatico roda a task: o usuario, {} (ambiente da
    maquina) ou None (nao dispara agora).

    No servidor: so tasks com responsavel no OP que seja um usuario do Task Manager com o
    perfil completo, dentro do limite de execucoes simultaneas dele. Task sem responsavel
    fica para o disparo manual (quem disparar assume). No uso local vale o responsavel, se
    ele ja entrou no Task Manager; senao, roda com o ambiente da maquina."""
    user = users.get(task.get("assignee_id"))
    if not config.server_mode():
        return user or {}
    if not user or not user["ativo"] or users.missing(user):
        return None
    if busy.get(user["op_user_id"], 0) >= max(1, int(cfg["max_paralelo_usuario"])):
        return None
    return user


def dispatch_auto():
    cfg = config.load()
    while True:
        running = db.query("SELECT owner_id FROM task WHERE state = 'executando' "
                           "AND grupo_de IS NULL")
        if len(running) >= cfg["max_paralelo"]:
            evaluate()
            return
        busy = {}
        for r in running:
            busy[r["owner_id"]] = busy.get(r["owner_id"], 0) + 1
        picked = None
        for t in evaluate():
            if effective_mode(t, cfg) != "auto" or project_paused(t["project"]):
                continue
            owner = auto_owner(t, cfg, busy)
            if owner is not None:
                picked = (t, owner or None)
                break
        if not picked:
            return
        runner.start(picked[0]["op_id"], "agente", user=picked[1])


def estimate_pending_areas():
    cfg = config.load()
    task = db.one("SELECT * FROM task WHERE state = 'fila' AND areas_status = 'pendente' "
                  "ORDER BY queue_pos LIMIT 1")
    if not task:
        return
    pcfg = config.project(cfg, task["project"])
    if pcfg and pcfg["path"]:
        # roda com o Claude de quem pos a task na fila (no servidor nao ha login da maquina)
        user = users.get(task["queued_by"]) or users.get(task["owner_id"])
        if config.server_mode() and {"login", "credencial do Claude"} & set(users.missing(user)):
            with db.tx() as conn:
                db.update_task(conn, task["op_id"], areas_status="erro")
                db.log_event(conn, task["op_id"], "erro", "estimativa de areas: quem pos a "
                             "task na fila nao tem credencial do Claude no perfil; defina as "
                             "areas manualmente ou peca a estimativa de novo")
            return
        with users.acting_as(user):
            areas.estimate_and_store(task["op_id"], pcfg)
        evaluate()


# --- loops -----------------------------------------------------------------

_stop = threading.Event()
_kicks = {}


def kick(name):
    """Acorda um loop antes do intervalo (ex.: apos uma acao na UI)."""
    if name in _kicks:
        _kicks[name].set()


def _loop(name, interval_fn, fn):
    ev = _kicks.setdefault(name, threading.Event())
    while not _stop.is_set():
        try:
            fn()
        except Exception:  # noqa: BLE001 - loop nao pode morrer
            log.exception("loop %s falhou", name)
        ev.wait(interval_fn())
        ev.clear()


def start_loops():
    def every(minutes_key):
        return lambda: max(1, config.load()[minutes_key]) * 60

    loops = [
        ("dispatch", lambda: 15, dispatch_auto),
        ("areas", lambda: 10, estimate_pending_areas),
        ("guard", lambda: 60, runner.guard),
        ("merge", every("poll_merge_min"), merge_watch.check),
        ("sync", every("poll_op_min"), op_sync.sync),
    ]
    for name, interval, fn in loops:
        threading.Thread(target=_loop, args=(name, interval, fn), name=f"tm-{name}",
                         daemon=True).start()


def stop_loops():
    _stop.set()
    for ev in _kicks.values():
        ev.set()
