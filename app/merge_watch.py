"""Acompanha o MR/PR das tasks ate o merge.

Olha as tasks com MR aberto e tambem as 'executando' que nao tem agente vivo
neste processo (disparadas para o terminal, ou app reiniciado no meio): quando
o MR aparece, elas passam para 'mr_aberto' sozinhas. Num grupo so o lider e
consultado; o estado dele e espelhado nos membros.
"""
import hashlib
import json
import logging
import re

from . import config, db, gitutil, hosts, runner, users

log = logging.getLogger(__name__)

# prefixo do last_error escrito pelo watcher: so ele apaga o que ele mesmo escreveu
PROBLEM = "MR: "


def check(only=None):
    """`only` = op_id do lider, para conferir uma task so (botao na tela)."""
    cfg = config.load()
    tasks = db.query("SELECT * FROM task WHERE branch IS NOT NULL "
                     "AND state IN ('executando', 'mr_aberto') AND grupo_de IS NULL")
    for t in tasks:
        if only and t["op_id"] != only:
            continue
        if t["state"] == "executando" and runner.is_live(t["op_id"]):
            continue
        pcfg = config.project(cfg, t["project"])
        if not pcfg or not pcfg["path"]:
            continue
        # uma task com problema nao pode impedir a conferencia das outras
        try:
            _check_one(t, pcfg, cfg)
        except Exception as exc:  # noqa: BLE001
            log.exception("conferencia do MR da #%s falhou", t["op_id"])
            _note_problem(t, f"nao consegui consultar o MR: {type(exc).__name__}: {exc}")


def _check_one(t, pcfg, cfg):
    # consulta o host (git e API) e move o card com as credenciais do dono da task
    with users.acting_as(users.get(t["owner_id"])):
        host = hosts.for_project(pcfg, cfg)
        st = host.mr_status(t["branch"], t["mr_url"])
        _note_api(t["project"], host.api_error)
        if st["state"] == "inexistente":
            if t["state"] == "mr_aberto":
                _note_problem(t, _not_found(t, host))
            return
        if st["state"] == "aberto":
            st["conflito"] = gitutil.merge_conflicts(pcfg["path"], pcfg["base"], t["branch"])
        _apply(t, st, cfg)
        if st["state"] == "aberto":
            auto_fix_pipeline(t["op_id"], pcfg, host, cfg)


def _not_found(task, host):
    """Por que o watcher nao consegue tirar a task de 'MR aberto'."""
    why = (f"a API nao respondeu ({host.api_error}) e o branch {task['branch']} nao esta mais "
           "no remote; squash merge so e visto pela API") if host.api_error else \
        f"o host nao tem MR do branch {task['branch']}"
    return (f"nao consegui confirmar o merge: {why}. Se o MR ja foi mergeado, "
            "use \"Marcar como mergeada\"")


def _note_problem(task, msg):
    """Deixa o motivo no card (last_error) e na timeline, uma vez por motivo."""
    msg = PROBLEM + msg
    if task["last_error"] == msg:
        return
    with db.tx() as conn:
        db.update_task(conn, task["op_id"], last_error=msg)
        db.log_event(conn, task["op_id"], "alerta", msg)


api_errors = {}     # projeto -> por que o pipeline dos MRs dele nao e monitorado


def _note_api(project, error):
    """Avisa (uma vez por motivo) quando o host nao deixa ler o pipeline dos MRs."""
    if api_errors.get(project) == error:
        return
    api_errors[project] = error
    with db.tx() as conn:
        db.log_event(conn, None, "alerta" if error else "info",
                     f"{project}: pipeline dos MRs nao monitorado: {error}" if error
                     else f"{project}: pipeline dos MRs voltou a ser monitorado")


def failed_jobs(pipe, limit=4):
    jobs = [j["name"] + (f" ({j['stage']})" if j.get("stage") else "")
            for j in (pipe or {}).get("jobs") or []]
    return ", ".join(jobs[:limit]) + (f" +{len(jobs) - limit}" if len(jobs) > limit else "")


def _apply_pipeline(conn, task, pipe):
    """Guarda o pipeline do MR e avisa na timeline quando ele falha (ou volta a passar)."""
    old = db.pipeline_of(task)
    if pipe == old:
        return
    db.update_task(conn, task["op_id"], pipeline=json.dumps(pipe, ensure_ascii=False)
                   if pipe else None)
    was = (old or {}).get("status")
    now = (pipe or {}).get("status")
    if now == "falhou" and (was != "falhou" or old.get("id") != pipe.get("id")):
        db.log_event(conn, task["op_id"], "alerta",
                     "pipeline do MR falhou" + (f": {failed_jobs(pipe)}" if pipe["jobs"] else ""))
    elif now == "passou" and was != "passou":
        db.log_event(conn, task["op_id"], "info", "pipeline do MR passou")


def _apply_conflict(conn, task, files):
    """Guarda os arquivos em conflito com a base e avisa quando o conflito surge ou some.
    `files` None = nao deu para saber: fica como estava."""
    if files is None:
        return
    old = db.conflict_of(task)
    if files == old:
        return
    db.update_task(conn, task["op_id"], conflito=json.dumps(files) if files else None)
    if files and not old:
        db.log_event(conn, task["op_id"], "alerta", "MR em conflito com a base: "
                     + ", ".join(files[:4]) + (f" +{len(files) - 4}" if len(files) > 4 else ""))
    elif old and not files:
        db.log_event(conn, task["op_id"], "info", "MR nao esta mais em conflito com a base")


def _apply(task, st, cfg):
    op_id, url = task["op_id"], st.get("url") or task["mr_url"]
    moved_to_review = False
    with db.tx() as conn:
        if st["state"] == "mergeado":
            db.set_state(conn, op_id, "mergeada", "MR mergeado", mr_url=url,
                         merged_at=db.now(), alert=None, last_error=None)
        elif st["state"] == "fechado":
            db.set_state(conn, op_id, "falhou", "MR fechado sem merge", mr_url=url,
                         last_error="MR fechado sem merge")
        elif st["state"] == "aberto" and task["state"] == "executando":
            db.set_state(conn, op_id, "mr_aberto", "MR detectado", mr_url=url)
            moved_to_review = True
        elif url != task["mr_url"]:
            db.update_task(conn, op_id, mr_url=url)
        if st["state"] == "aberto" and (task["last_error"] or "").startswith(PROBLEM):
            db.update_task(conn, op_id, last_error=None)    # o MR voltou a ser lido
            db.log_event(conn, op_id, "info", "MR voltou a ser consultado normalmente")
        _apply_conflict(conn, task, st.get("conflito") if st["state"] == "aberto" else [])
        if "pipeline" in st:
            _apply_pipeline(conn, task, st["pipeline"] if st["state"] == "aberto" else None)
    if moved_to_review and task["op_status"] != cfg["status"]["desenvolvido"]:
        runner.move_op(op_id, cfg["status"]["desenvolvido"])


def failure_signature(pipe, host):
    """Identidade de uma falha de pipeline: os jobs que quebraram e o fim do log de cada
    um, sem os numeros (horarios, duracoes, ids mudam a cada execucao)."""
    parts = []
    for job in sorted(pipe.get("jobs") or [], key=lambda j: str(j.get("name"))):
        log = " ".join(re.sub(r"\d+", "#", host.job_log(job, 1500) or "").split())
        parts.append(f"{job.get('name')}|{log}")
    return hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()


def auto_fix_pipeline(op_id, pcfg, host, cfg):
    """Pipeline do MR falhou e o projeto liga `pipeline_auto`: retoma o agente sozinho.

    Para e chama o dev quando ja tentou `pipeline_tentativas` vezes ou quando a falha de
    agora e a mesma da tentativa anterior (o agente nao esta progredindo). Cada pipeline
    e tratado uma vez; o contador zera quando o pipeline passa."""
    task = db.get_task(op_id)
    pipe = db.pipeline_of(task)
    auto = db.json_of(task, "pipe_auto") or {}
    if pipe and pipe.get("status") == "passou" and auto:
        with db.tx() as conn:
            db.update_task(conn, op_id, pipe_auto=None)
        return
    if not pcfg["pipeline_auto"] or task["state"] != "mr_aberto" or not pipe \
            or pipe.get("status") != "falhou" or runner.is_live(op_id):
        return
    done = int(auto.get("n") or 0)
    key = str(pipe.get("id") or f"tentativa-{done}")    # host sem id de pipeline (GitHub)
    if auto.get("pipeline") == key:
        return                                          # este pipeline ja foi tratado
    limit = max(0, int(pcfg["pipeline_tentativas"]))
    sig = failure_signature(pipe, host)
    stop = None
    if done and auto.get("sig") == sig:
        stop = "a mesma falha voltou depois da correcao"
    elif done >= limit:
        stop = f"ja foram {done} tentativa(s)"
    if stop:
        with db.tx() as conn:
            db.update_task(conn, op_id, pipe_auto=json.dumps(
                {"n": done, "pipeline": key, "sig": sig, "parou": stop}))
            db.log_event(conn, op_id, "alerta",
                         f"correcao automatica do pipeline parou: {stop}. Precisa de voce")
        return
    running = db.one("SELECT COUNT(*) AS n FROM task WHERE state = 'executando' "
                     "AND grupo_de IS NULL")["n"]
    if running >= cfg["max_paralelo"]:
        return                                          # sem vaga: tenta no proximo ciclo
    try:
        runner.followup(op_id, runner.PIPELINE_FIX)
    except runner.RunError:
        return
    with db.tx() as conn:
        db.update_task(conn, op_id, pipe_auto=json.dumps(
            {"n": done + 1, "pipeline": key, "sig": sig}))
        db.log_event(conn, op_id, "info",
                     f"correcao automatica do pipeline: tentativa {done + 1} de {limit}")
