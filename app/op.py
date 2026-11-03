"""Cliente OpenProject: reutiliza ~/.claude/scripts/openproject_task.py.

O script e a implementacao unica da integracao (config, auth, move com
assignee). Aqui so adaptamos o `die()` dele, que chama sys.exit, para uma
excecao que o servidor consegue tratar.
"""
import functools
import json
import os
import sys
import urllib.parse
from pathlib import Path

_SCRIPTS = Path(os.environ.get("OPENPROJECT_SCRIPTS",
                               Path.home() / ".claude" / "scripts"))
sys.path.insert(0, str(_SCRIPTS))
import openproject_task as opt  # noqa: E402


class OpError(Exception):
    pass


def _guard(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except SystemExit as exc:  # die() do script
            raise OpError(f"OpenProject: falha (codigo {exc.code}); veja o stderr do servidor")
        except opt.ApiError as exc:
            raise OpError(f"OpenProject HTTP {exc.status}: {exc.message}")
    return wrapper


@functools.lru_cache(maxsize=1)
def _cfg():
    return opt.load_config()


def cfg():
    return _guard(_cfg)()


@_guard
def api(method, path, body=None):
    return opt.api(_cfg(), method, path, body)


def url(op_id):
    return f"{cfg()['url']}/work_packages/{op_id}"


@_guard
def list_projects():
    data = opt.api(_cfg(), "GET", "/api/v3/projects?pageSize=500")
    return [{"identifier": e["identifier"], "name": e["name"]}
            for e in data["_embedded"]["elements"]]


@_guard
def closed_statuses():
    data = opt.api(_cfg(), "GET", "/api/v3/statuses")
    return {e["name"] for e in data["_embedded"]["elements"] if e.get("isClosed")}


@_guard
def open_work_packages(identifier):
    """Work packages abertos do projeto (mesmo filtro do `list` do script)."""
    out, offset = [], 1
    while True:
        query = urllib.parse.urlencode({
            "filters": json.dumps([{"status": {"operator": "o", "values": []}}]),
            "pageSize": "200",
            "offset": str(offset),
            "sortBy": json.dumps([["priority", "desc"], ["id", "asc"]]),
        })
        data = opt.api(_cfg(), "GET",
                       f"/api/v3/projects/{identifier}/work_packages?{query}")
        els = data["_embedded"]["elements"]
        out.extend(els)
        if len(out) >= data.get("total", 0) or not els:
            return out
        offset += 1


@functools.lru_cache(maxsize=1)
@_guard
def priority_ranks():
    """{nome: posicao} das prioridades do OP; posicao maior = mais urgente."""
    data = opt.api(_cfg(), "GET", "/api/v3/priorities")
    return {e["name"]: e["position"] for e in data["_embedded"]["elements"]}


@_guard
def work_package(op_id):
    return opt.api(_cfg(), "GET", f"/api/v3/work_packages/{op_id}")


def _href_id(link):
    return int(link["href"].rstrip("/").rsplit("/", 1)[-1])


@_guard
def predecessors(op_id):
    """Tasks de que `op_id` depende, a partir das relacoes do OP.

    precedes/blocks: `to` depende de `from`; follows/blocked: `from` depende
    de `to`. Retorna lista de dicts {id, subject, rel_id}."""
    data = opt.api(_cfg(), "GET", f"/api/v3/work_packages/{op_id}/relations")
    out = []
    for rel in data["_embedded"]["elements"]:
        links = rel["_links"]
        src, dst = _href_id(links["from"]), _href_id(links["to"])
        kind = rel["type"]
        if kind in ("precedes", "blocks") and dst == op_id:
            out.append({"id": src, "subject": links["from"].get("title", ""),
                        "rel_id": rel["id"]})
        elif kind in ("follows", "blocked") and src == op_id:
            out.append({"id": dst, "subject": links["to"].get("title", ""),
                        "rel_id": rel["id"]})
    return out


@_guard
def add_dependency(op_id, depende_de):
    """Cria no OP a relacao `op_id` segue (follows) `depende_de`."""
    return opt.api(_cfg(), "POST", f"/api/v3/work_packages/{op_id}/relations",
                   {"type": "follows",
                    "_links": {"to": {"href": f"/api/v3/work_packages/{depende_de}"}}})


@_guard
def remove_relation(rel_id):
    try:
        opt.api(_cfg(), "DELETE", f"/api/v3/relations/{rel_id}")
    except json.JSONDecodeError:
        pass  # 204 sem corpo: o api() do script sempre tenta decodificar JSON


@_guard
def move(op_id, status):
    """Muda o status (e preenche o responsavel se vazio).

    Retorna (status anterior, nome do responsavel apos o move)."""
    cur, updated, _assigned = opt.move_wp(_cfg(), op_id, status)
    return cur, opt.wp_assignee(updated)[1] or ""
