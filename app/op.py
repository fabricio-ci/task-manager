"""Cliente OpenProject: reutiliza o openproject_task.py do kit openproject-devtools.

O script e a implementacao unica da integracao (config, auth, move com assignee). Ele vem
de OPENPROJECT_SCRIPTS ou ~/.claude/scripts; sem ele (imagem Docker), da copia em
app/vendor. Aqui adaptamos o `die()` dele, que chama sys.exit, para uma excecao que o
servidor consegue tratar, e acrescentamos a autenticacao Bearer (OAuth do usuario).

Credencial de cada chamada: o token OAuth do usuario corrente (app/users.py), quando ha
um usuario em contexto com login valido; senao, o token de servico (OPENPROJECT_URL /
OPENPROJECT_API_KEY, ou ~/.claude/openproject.json no uso local).
"""
import functools
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import auth, users

_SCRIPTS = Path(os.environ.get("OPENPROJECT_SCRIPTS", Path.home() / ".claude" / "scripts"))
if not (_SCRIPTS / "openproject_task.py").exists():
    _SCRIPTS = Path(__file__).resolve().parent / "vendor"
sys.path.insert(0, str(_SCRIPTS))
import openproject_task as opt  # noqa: E402


class OpError(Exception):
    pass


_basic_api = opt.api


def _api(cfg, method, path, body=None):
    """opt.api com Bearer quando a config traz o token OAuth do usuario. Substitui o do
    script para que as funcoes dele (move_wp, status_map) usem a mesma credencial."""
    if not cfg.get("bearer"):
        return _basic_api(cfg, method, path, body)
    url = path if path.startswith("http") else cfg["url"] + path
    headers = {"Authorization": f"Bearer {cfg['bearer']}", "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail).get("message", detail)
        except ValueError:
            pass
        raise opt.ApiError(exc.code, detail)
    except urllib.error.URLError as exc:
        raise OpError(f"falha de conexao com {cfg['url']}: {exc.reason}")


opt.api = _api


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
def _service_cfg():
    return opt.load_config()


def service_url():
    return _guard(_service_cfg)()["url"]


def _cfg():
    """Config da chamada: OAuth do usuario corrente ou, sem ele, o token de servico."""
    token = auth.op_token(users.current())
    if token:
        return {"url": auth.op_url(), "bearer": token, "default_type": "Tarefa",
                "default_status": "Novo"}
    return _service_cfg()


def cfg():
    return _guard(_cfg)()


@_guard
def api(method, path, body=None):
    return opt.api(_cfg(), method, path, body)


def url(op_id):
    return f"{auth.op_url()}/work_packages/{op_id}"


@_guard
def me():
    return opt.api(_cfg(), "GET", "/api/v3/users/me")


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


def assignee_id(wp):
    """id do responsavel do work package no OP (None = sem responsavel)."""
    link = wp["_links"].get("assignee") or {}
    return _href_id(link) if link.get("href") else None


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
def move(op_id, status, assignee=None):
    """Muda o status e preenche o responsavel se vazio: `assignee` (id no OP) ou, sem ele,
    o usuario corrente; sem usuario em contexto, o default_assignee da config do script.

    Retorna (status anterior, nome do responsavel, id do responsavel) apos o move."""
    cur_user = users.current()
    assignee = assignee or (cur_user or {}).get("op_user_id")
    cur, updated, _assigned = opt.move_wp(_cfg(), op_id, status, assignee=assignee)
    uid, name = opt.wp_assignee(updated)
    return cur, name or "", int(uid) if uid else None
