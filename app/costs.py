"""Resumo do custo das execucoes (o `total_cost_usd` que o Claude Code informa em cada uma).

E uma estimativa do proprio Claude Code a preco de API: em plano por assinatura nao e o
valor cobrado, mas serve para comparar tasks, projetos e semanas.
"""
from datetime import datetime, timedelta

KINDS = {"agente": "implementar", "correcao": "pedidos e correções", "areas": "estimar áreas",
         "revisao": "revisão independente", "console": "console"}


def _when(iso):
    try:
        return datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return None


def summary(runs, chats, now=None, weeks=8, top=10):
    """`runs` = linhas de run com custo (task_id, kind, started_at, cost_usd, project, subject,
    state); `chats` = mensagens do console com custo (started_at, cost_usd, project).
    Funcao pura, coberta por testes."""
    now = now or datetime.now()
    items = [dict(r, kind=r["kind"] if r["kind"] in KINDS else "agente") for r in runs]
    items += [dict(c, kind="console", task_id=None) for c in chats]
    for it in items:
        it["when"] = _when(it["started_at"])
        it["cost"] = float(it["cost_usd"] or 0)

    def window(days):
        since = now - timedelta(days=days)
        rows = [i for i in items if i["when"] and i["when"] >= since]
        return {"custo": sum(i["cost"] for i in rows), "execucoes": len(rows)}

    by_kind = {}
    for i in items:
        slot = by_kind.setdefault(i["kind"], {"tipo": KINDS[i["kind"]], "custo": 0.0,
                                              "execucoes": 0})
        slot["custo"] += i["cost"]
        slot["execucoes"] += 1

    month_ago = now - timedelta(days=30)
    projects = {}
    for i in items:
        name = i.get("project") or "(console, todos os projetos)"
        p = projects.setdefault(name, {"projeto": name, "custo": 0.0, "custo_30d": 0.0,
                                       "execucoes": 0, "ids": set()})
        p["custo"] += i["cost"]
        p["execucoes"] += 1
        if i["when"] and i["when"] >= month_ago:
            p["custo_30d"] += i["cost"]
        if i["task_id"]:
            p["ids"].add(i["task_id"])
    for p in projects.values():
        p["tasks"] = len(p.pop("ids"))
        p["media_task"] = p["custo"] / p["tasks"] if p["tasks"] else None

    monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0,
                                                           microsecond=0)
    by_week = []
    for n in range(weeks):
        start = monday - timedelta(weeks=n)
        rows = [i for i in items if i["when"] and start <= i["when"] < start + timedelta(weeks=1)]
        by_week.append({"inicio": start.date().isoformat(),
                        "custo": sum(i["cost"] for i in rows), "execucoes": len(rows),
                        "tasks": len({i["task_id"] for i in rows if i["task_id"]})})

    tasks = {}
    for i in items:
        if not i["task_id"]:
            continue
        t = tasks.setdefault(i["task_id"], {"op_id": i["task_id"], "subject": i.get("subject"),
                                            "project": i.get("project"), "state": i.get("state"),
                                            "custo": 0.0, "execucoes": 0})
        t["custo"] += i["cost"]
        t["execucoes"] += 1

    return {
        "total": {"custo": sum(i["cost"] for i in items), "execucoes": len(items)},
        "d7": window(7), "d30": window(30),
        "tipos": sorted(by_kind.values(), key=lambda k: -k["custo"]),
        "projetos": sorted(projects.values(), key=lambda p: -p["custo"]),
        "semanas": by_week,
        "tasks": sorted(tasks.values(), key=lambda t: -t["custo"])[:top],
    }


def by_user(runs, chats, names, now=None):
    """Custo por usuario (runs e mensagens do console com `user_id`), maior primeiro.
    `names` = {user_id: nome}; execucoes sem usuario (antes do login) ficam juntas."""
    now = now or datetime.now()
    month_ago = now - timedelta(days=30)
    out = {}
    for r in list(runs) + list(chats):
        uid = r.get("user_id")
        slot = out.setdefault(uid, {"usuario": names.get(uid) or ("(sem usuário)" if uid is None
                                                                  else f"#{uid}"),
                                    "custo": 0.0, "custo_30d": 0.0, "execucoes": 0})
        cost = float(r.get("cost_usd") or 0)
        slot["custo"] += cost
        slot["execucoes"] += 1
        when = _when(r.get("started_at"))
        if when and when >= month_ago:
            slot["custo_30d"] += cost
    return sorted(out.values(), key=lambda u: -u["custo"])