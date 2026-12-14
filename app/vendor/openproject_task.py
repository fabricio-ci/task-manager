#!/usr/bin/env python3
"""
openproject_task.py - Cria tarefas (work packages) no OpenProject via API v3.

Reutilizavel em qualquer projeto da organizacao. Sem dependencias externas
(somente stdlib), entao roda com qualquer Python 3 sem pip install.

O projeto-alvo no OpenProject e resolvido pelo IDENTIFIER, que por convencao
e igual ao nome da pasta do repositorio git (ex.: xsecurity-auth). Se o
projeto nao existir no OpenProject, o script FALHA (nao cria projeto).

Configuracao (ordem de precedencia):
  1. Variaveis de ambiente OPENPROJECT_URL e OPENPROJECT_API_KEY
  2. Arquivo JSON em ~/.claude/openproject.json
     { "url": "...", "api_key": "...", "default_type": "Tarefa", "default_status": "Novo",
       "default_assignee": 5 }   # id do usuario responsavel padrao (opcional)

Exemplos:
  python openproject_task.py create --subject "Implementar blacklist org-level"
  python openproject_task.py create -p xsecurity-auth -s "Corrigir 401 no /auth/me" \
      -d "Detalhes em **markdown**." --type Bug
  python openproject_task.py create -s "POC" --dry-run
  python openproject_task.py projects        # lista projetos (identifier | name)
  python openproject_task.py list            # tarefas abertas do projeto do repo
  python openproject_task.py list -p xsecurity-kms --all
  python openproject_task.py create -s "[LGPD] ROPA" --category LGPD
  python openproject_task.py cat 182 CHAT     # categoria (tag) de uma existente
  python openproject_task.py prio 116 Imediata
  python openproject_task.py move 205 "Em andamento"   # move e ja assume o card
  python openproject_task.py assign 205 206            # responsavel = default_assignee
  python openproject_task.py assign --closed --dry-run # backfill nos fechados
  python openproject_task.py reproject 191 -p xsecuriry-the-guardian  # muda de projeto
"""
import argparse
import base64
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".claude", "openproject.json")
# Repo cujo nome nao e o identifier do projeto (monorepo com varios servicos,
# repo com nome diferente do projeto): ver load_project_map().
PROJECT_MAP_PATH = os.path.join(os.path.expanduser("~"), ".claude",
                                "openproject-projetos.json")

# Kanban padrao da organizacao: colunas = status (na ordem de exibicao).
DEFAULT_KANBAN = ["Novo", "Em andamento", "Desenvolvido", "Em testes",
                  "Testado", "Fechado"]


def load_config():
    cfg = {}
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
    url = os.environ.get("OPENPROJECT_URL") or cfg.get("url")
    key = os.environ.get("OPENPROJECT_API_KEY") or cfg.get("api_key")
    if not url or not key:
        die("Config ausente: defina OPENPROJECT_URL/OPENPROJECT_API_KEY "
            f"ou preencha {CONFIG_PATH}")
    cfg["url"] = url.rstrip("/")
    cfg["api_key"] = key
    cfg.setdefault("default_type", "Tarefa")
    cfg.setdefault("default_status", "Novo")
    return cfg


def die(msg, code=1):
    print(f"ERRO: {msg}", file=sys.stderr)
    sys.exit(code)


def api(cfg, method, path, body=None):
    """Chama a API v3. `path` pode ser absoluto (/api/v3/...) ou href HAL."""
    url = path if path.startswith("http") else cfg["url"] + path
    token = base64.b64encode(f"apikey:{cfg['api_key']}".encode()).decode()
    headers = {
        "Authorization": f"Basic {token}",
        "Accept": "application/json",
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail).get("message", detail)
        except Exception:
            pass
        raise ApiError(exc.code, detail)
    except urllib.error.URLError as exc:
        die(f"Falha de conexao com {cfg['url']}: {exc.reason}")


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message


def _git_out(*args):
    try:
        return subprocess.check_output(
            ["git", *args], stderr=subprocess.DEVNULL).decode().strip()
    except Exception:
        return ""


def main_repo_name():
    """Nome da pasta do repositorio PRINCIPAL, mesmo de dentro de um worktree.

    `--show-toplevel` num worktree devolve a pasta do worktree (`wt-<algo>`),
    que nao e projeto no OpenProject (invariante 14 do infra-xsecurity).
    O `--git-common-dir` aponta para o `.git` do repo principal nos dois casos."""
    common = os.path.normpath(
        _git_out("rev-parse", "--path-format=absolute", "--git-common-dir") or ".")
    if os.path.basename(common) == ".git":
        return os.path.basename(os.path.dirname(common))
    # Submodule (`.git/modules/<nome>`) ou repo bare: fica a raiz do worktree.
    top = _git_out("rev-parse", "--show-toplevel")
    return os.path.basename(top or os.getcwd())


def load_project_map():
    """Tabela repo -> {prefixo de pasta: identifier}, em PROJECT_MAP_PATH."""
    if not os.path.exists(PROJECT_MAP_PATH):
        return {}
    with open(PROJECT_MAP_PATH, encoding="utf-8") as fh:
        return {k: v for k, v in json.load(fh).items() if not k.startswith("_")}


def _relative_area(area):
    """Caminho (de --area ou do cwd) relativo a raiz do worktree atual."""
    top = _git_out("rev-parse", "--show-toplevel")
    base = os.path.abspath(area) if area else os.getcwd()
    if not top:
        return ""
    rel = os.path.relpath(base, top).replace("\\", "/")
    return "" if rel == "." or rel.startswith("..") else rel + "/"


def current_repo_name(area=None):
    """Projeto-alvo: tabela de PROJECT_MAP_PATH pelo prefixo de pasta mais longo
    (`area` = caminho do codigo; sem ele, o cwd); sem entrada, o nome do repo.

    Ex.: no infra-xsecurity, --area backend/app -> xsecurity-orquestrador."""
    repo = main_repo_name()
    entry = load_project_map().get(repo)
    if not entry:
        return repo
    rel = _relative_area(area)
    matches = [p for p in entry if p and rel.startswith(p)]
    if matches:
        return entry[max(matches, key=len)]
    return entry.get("", repo)


def get_project(cfg, identifier):
    try:
        return api(cfg, "GET", f"/api/v3/projects/{identifier}")
    except ApiError as exc:
        if exc.status == 404:
            die(f"Projeto '{identifier}' nao existe no OpenProject. "
                "Crie o projeto primeiro (decisao de gestao) ou use -p <identifier>.")
        raise


def resolve_link(cfg, collection_path, name):
    """Resolve id de um Type/Status pelo nome (case-insensitive)."""
    data = api(cfg, "GET", collection_path)
    for el in data["_embedded"]["elements"]:
        if el["name"].strip().lower() == name.strip().lower():
            return el["id"], el["name"]
    opts = ", ".join(e["name"] for e in data["_embedded"]["elements"])
    die(f"'{name}' nao encontrado em {collection_path}. Opcoes: {opts}")


def resolve_category(cfg, project, name):
    """Resolve id de uma Category pelo nome (case-insensitive).

    `project` aceita identifier ou id numerico. A API v3 NAO cria categoria
    (so GET), por isso o valor precisa existir nas configuracoes do projeto."""
    data = api(cfg, "GET", f"/api/v3/projects/{project}/categories")
    els = data["_embedded"]["elements"]
    for el in els:
        if el["name"].strip().lower() == name.strip().lower():
            return el["id"], el["name"]
    opts = ", ".join(e["name"] for e in els) or "(nenhuma cadastrada)"
    die(f"Categoria '{name}' nao existe em '{project}'. Opcoes: {opts}\n"
        f"     A API v3 nao cria categoria; cadastre em "
        f"{cfg['url']}/projects/{project}/settings/categories")


def cmd_projects(cfg, _args):
    data = api(cfg, "GET", "/api/v3/projects?pageSize=200")
    rows = [(e["identifier"], e["name"]) for e in data["_embedded"]["elements"]]
    width = max((len(r[0]) for r in rows), default=10)
    for ident, name in rows:
        print(f"{ident.ljust(width)}  |  {name}")


def cmd_list(cfg, args):
    """Lista work packages do projeto (default: apenas os abertos)."""
    identifier = args.project or current_repo_name()
    get_project(cfg, identifier)  # valida o identifier (404 com mensagem clara)

    filters = []
    if args.status:
        sid, _ = resolve_link(cfg, "/api/v3/statuses", args.status)
        filters.append({"status": {"operator": "=", "values": [str(sid)]}})
    elif not args.all:
        # operator 'o' = open (status nao-fechado), 'c' = closed
        filters.append({"status": {"operator": "o", "values": []}})

    query = urllib.parse.urlencode({
        "filters": json.dumps(filters),
        "pageSize": "200",
        "sortBy": json.dumps([["priority", "desc"], ["id", "asc"]]),
    })
    data = api(cfg, "GET",
               f"/api/v3/projects/{identifier}/work_packages?{query}")

    rows = []
    for wp in data["_embedded"]["elements"]:
        links = wp["_links"]
        rows.append((str(wp["id"]),
                     links["priority"]["title"],
                     links["status"]["title"],
                     wp["subject"]))
    if not rows:
        print(f"(nenhum work package em '{identifier}' com esse filtro)")
        return

    w_id = max(len(r[0]) for r in rows)
    w_prio = max(len(r[1]) for r in rows)
    w_st = max(len(r[2]) for r in rows)
    for wid, prio, status, subject in rows:
        print(f"#{wid.ljust(w_id)}  |  {prio.ljust(w_prio)}  |  "
              f"{status.ljust(w_st)}  |  {subject}")
    print(f"\n{len(rows)} de {data.get('total', len(rows))} "
          f"em '{identifier}'")


def cmd_create(cfg, args):
    identifier = args.project or current_repo_name(getattr(args, "area", None))
    project = get_project(cfg, identifier)
    pid = project["id"]
    pname = project["name"]

    type_id, type_name = resolve_link(cfg, "/api/v3/types", args.type)

    payload = {
        "subject": args.subject,
        "_links": {"type": {"href": f"/api/v3/types/{type_id}"}},
    }
    description = args.description
    if getattr(args, "file", None):
        with open(args.file, "r", encoding="utf-8") as fh:
            description = fh.read()
    if description:
        payload["description"] = {"format": "markdown", "raw": description}
    if args.status:
        sid, _ = resolve_link(cfg, "/api/v3/statuses", args.status)
        payload["_links"]["status"] = {"href": f"/api/v3/statuses/{sid}"}
    cat_name = None
    if args.category:
        cat_id, cat_name = resolve_category(cfg, identifier, args.category)
        payload["_links"]["category"] = {"href": f"/api/v3/categories/{cat_id}"}
    assignee = args.assignee or cfg.get("default_assignee")
    if assignee:
        payload["_links"]["assignee"] = {"href": f"/api/v3/users/{assignee}"}
    if args.parent:
        payload["_links"]["parent"] = {"href": f"/api/v3/work_packages/{args.parent}"}

    if args.dry_run:
        print(f"[dry-run] Projeto: {identifier} (id {pid}, '{pname}')")
        print(f"[dry-run] Tipo: {type_name} (id {type_id})")
        if cat_name:
            print(f"[dry-run] Categoria: {cat_name} (id {cat_id})")
        print("[dry-run] Payload:")
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    create_href = (project.get("_links", {})
                   .get("createWorkPackageImmediately", {})
                   .get("href")) or f"/api/v3/projects/{pid}/work_packages"
    wp = api(cfg, "POST", create_href, payload)

    wp_id = wp["id"]
    web_url = f"{cfg['url']}/work_packages/{wp_id}"
    print(f"OK: {type_name} #{wp_id} criada em '{pname}' ({identifier})"
          + (f" [categoria: {cat_name}]" if cat_name else ""))
    print(f"    {wp['subject']}")
    print(f"    {web_url}")


def status_map(cfg):
    data = api(cfg, "GET", "/api/v3/statuses")
    return {e["name"].strip().lower(): (e["id"], e["name"])
            for e in data["_embedded"]["elements"]}


def resolve_assignee(cfg, explicit=None):
    """ID do usuario a atribuir: --assignee explicito ou default_assignee da config."""
    return explicit or cfg.get("default_assignee")


def wp_assignee(wp):
    """(id, nome) do assignee atual do work package, ou (None, None)."""
    link = wp["_links"].get("assignee") or {}
    href = link.get("href")
    if not href:
        return None, None
    return href.rstrip("/").rsplit("/", 1)[-1], link.get("title")


def move_wp(cfg, wp_id, status, assignee=None, no_assign=False):
    """Muda o status de um work package; preenche o responsavel se vazio.

    Retorna (status_anterior, work_package_atualizado, assignee_preenchido).
    Reutilizado pelo Task Manager, por isso nao imprime nada."""
    smap = status_map(cfg)
    key = status.strip().lower()
    if key not in smap:
        die(f"Status '{status}' nao existe. Opcoes: "
            + ", ".join(v[1] for v in smap.values()))
    sid, _sname = smap[key]
    wp = api(cfg, "GET", f"/api/v3/work_packages/{wp_id}")
    cur = wp["_links"]["status"]["title"]
    links = {"status": {"href": f"/api/v3/statuses/{sid}"}}

    cur_assignee_id, _ = wp_assignee(wp)
    user_id = None if no_assign else resolve_assignee(cfg, assignee)
    if user_id and not cur_assignee_id:
        links["assignee"] = {"href": f"/api/v3/users/{user_id}"}

    updated = api(cfg, "PATCH", f"/api/v3/work_packages/{wp_id}",
                  {"lockVersion": wp["lockVersion"], "_links": links})
    return cur, updated, "assignee" in links


def cmd_move(cfg, args):
    """Move um card entre colunas = muda o status do work package.

    Aproveita o PATCH para preencher o responsavel (assignee) quando o card
    esta sem ninguem: quem move o card fez o trabalho, e assignee vazio
    some do relatorio de produtividade. Nao sobrescreve assignee de outra
    pessoa (para isso, `assign <id> --force`). Desliga com --no-assign."""
    cur, updated, assigned = move_wp(cfg, args.id, args.status,
                                     assignee=args.assignee,
                                     no_assign=args.no_assign)
    print(f"OK: #{args.id} movido de '{cur}' -> '{updated['_links']['status']['title']}'")
    assignee_name = (updated["_links"].get("assignee") or {}).get("title")
    if assigned:
        print(f"    responsavel: {assignee_name}")
    elif assignee_name:
        print(f"    responsavel (ja definido): {assignee_name}")


def assign_one(cfg, wp_id, user_id, force=False, wp=None):
    """Seta o assignee de um work package. Idempotente; nao sobrescreve
    responsavel de outra pessoa sem force. Retorna 'ok' | 'skip' | 'erro'."""
    if wp is None:
        wp = api(cfg, "GET", f"/api/v3/work_packages/{wp_id}")
    proj = wp["_links"]["project"]["title"]
    cur_id, cur_name = wp_assignee(wp)
    if cur_id == str(user_id):
        print(f"#{wp_id} ({proj}): ja '{cur_name}' - sem alteracao")
        return "skip"
    if cur_id and not force:
        print(f"#{wp_id} ({proj}): responsavel '{cur_name}' - preservado "
              f"(use --force para sobrescrever)")
        return "skip"
    try:
        updated = api(cfg, "PATCH", f"/api/v3/work_packages/{wp_id}",
                      {"lockVersion": wp["lockVersion"],
                       "_links": {"assignee": {"href": f"/api/v3/users/{user_id}"}}})
    except ApiError as exc:
        print(f"#{wp_id} ({proj}): ERRO {exc.message}", file=sys.stderr)
        return "erro"
    novo = (updated["_links"].get("assignee") or {}).get("title")
    de = f"'{cur_name}' -> " if cur_name else ""
    print(f"OK: #{wp_id} ({proj}) responsavel {de}'{novo}'")
    return "ok"


def cmd_assign(cfg, args):
    """Atribui responsavel (assignee) a work packages.

    Formas de uso:
      assign 123 124        # por id
      assign --closed       # todos os fechados sem responsavel (todos os projetos)
      assign --closed -p xsecurity-auth
      assign --open         # idem, mas os nao-fechados"""
    user_id = resolve_assignee(cfg, args.user)
    if not user_id:
        die("Sem usuario: passe --user <id> ou defina 'default_assignee' "
            f"em {CONFIG_PATH}.")
    user = api(cfg, "GET", f"/api/v3/users/{user_id}")

    targets = []  # (id, wp | None)
    if args.closed or args.open:
        op = "c" if args.closed else "o"
        filters = [{"status": {"operator": op, "values": []}}]
        query = urllib.parse.urlencode({
            "filters": json.dumps(filters), "pageSize": "200",
            "sortBy": json.dumps([["id", "asc"]]),
        })
        path = "/api/v3/work_packages?" + query
        if args.project:
            get_project(cfg, args.project)
            path = f"/api/v3/projects/{args.project}/work_packages?{query}"
        data = api(cfg, "GET", path)
        for wp in data["_embedded"]["elements"]:
            cur_id, _ = wp_assignee(wp)
            if cur_id and not args.force:
                continue
            targets.append((wp["id"], wp))
        escopo = "fechados" if args.closed else "abertos"
        alvo = args.project or "todos os projetos"
        print(f"{len(targets)} work package(s) {escopo} sem responsavel em {alvo} "
              f"-> {user['name']} (id {user_id})")
    for wid in args.ids:
        targets.append((wid, None))

    if not targets:
        print("(nada a fazer)")
        return
    if args.dry_run:
        for wid, wp in targets:
            subj = wp["subject"] if wp else ""
            print(f"[dry-run] #{wid}  {subj}")
        return

    tally = {"ok": 0, "skip": 0, "erro": 0}
    for wid, wp in targets:
        tally[assign_one(cfg, wid, user_id, force=args.force, wp=wp)] += 1
    print()
    print(f"{tally['ok']} atribuida(s), {tally['skip']} sem alteracao, "
          f"{tally['erro']} com erro.")


def cmd_reproject(cfg, args):
    """Muda o projeto de um work package (ex.: task aberta no repo errado).

    O tipo (Tarefa/Bug...) precisa estar habilitado no projeto destino,
    senao a API devolve 422."""
    project = get_project(cfg, args.project)
    pid, pname = project["id"], project["name"]
    wp = api(cfg, "GET", f"/api/v3/work_packages/{args.id}")
    lv = wp["lockVersion"]
    cur = wp["_links"]["project"]["title"]
    updated = api(cfg, "PATCH", f"/api/v3/work_packages/{args.id}",
                  {"lockVersion": lv,
                   "_links": {"project": {"href": f"/api/v3/projects/{pid}"}}})
    print(f"OK: #{args.id} movido de '{cur}' -> "
          f"'{updated['_links']['project']['title']}' ({args.project})")


def cmd_prio(cfg, args):
    """Seta a priority de um work package (Baixa/Normal/Alta/Imediata)."""
    pid, pname = resolve_link(cfg, "/api/v3/priorities", args.priority)
    wp = api(cfg, "GET", f"/api/v3/work_packages/{args.id}")
    cur = wp["_links"]["priority"]["title"]
    proj = wp["_links"]["project"]["title"]
    if cur == pname:
        print(f"#{args.id} ({proj}): ja '{pname}' - sem alteracao")
        return
    updated = api(cfg, "PATCH", f"/api/v3/work_packages/{args.id}",
                  {"lockVersion": wp["lockVersion"],
                   "_links": {"priority": {"href": f"/api/v3/priorities/{pid}"}}})
    print(f"OK: #{args.id} ({proj}) '{cur}' -> "
          f"'{updated['_links']['priority']['title']}'")
    print(f"    {wp['subject']}")


def cmd_cat(cfg, args):
    """Seta a categoria de um work package ja criado.

    Usado como tag: a categoria e campo unico e filtravel no board."""
    wp = api(cfg, "GET", f"/api/v3/work_packages/{args.id}")
    proj_id = wp["_links"]["project"]["href"].rstrip("/").rsplit("/", 1)[-1]
    cat_id, cat_name = resolve_category(cfg, proj_id, args.category)
    cur = (wp["_links"].get("category") or {}).get("title") or "(sem categoria)"
    if cur == cat_name:
        print(f"#{args.id}: ja '{cat_name}' - sem alteracao")
        return
    api(cfg, "PATCH", f"/api/v3/work_packages/{args.id}",
        {"lockVersion": wp["lockVersion"],
         "_links": {"category": {"href": f"/api/v3/categories/{cat_id}"}}})
    proj = wp["_links"]["project"]["title"]
    print(f"OK: #{args.id} ({proj}) categoria '{cur}' -> '{cat_name}'")
    print(f"    {wp['subject']}")


def cmd_desc(cfg, args):
    """Substitui a descricao (markdown) de um work package.
    Aceita -d texto ou --file caminho (UTF-8); opcionalmente -s novo titulo."""
    if not args.description and not args.file:
        die("Informe -d '<markdown>' ou --file <caminho>.")
    if args.file:
        with open(args.file, "r", encoding="utf-8") as fh:
            raw = fh.read()
    else:
        raw = args.description
    wp = api(cfg, "GET", f"/api/v3/work_packages/{args.id}")
    payload = {"lockVersion": wp["lockVersion"],
               "description": {"format": "markdown", "raw": raw}}
    if args.subject:
        payload["subject"] = args.subject
    updated = api(cfg, "PATCH", f"/api/v3/work_packages/{args.id}", payload)
    proj = wp["_links"]["project"]["title"]
    print(f"OK: #{args.id} ({proj}) descricao atualizada ({len(raw)} chars)")
    print(f"    {updated['subject']}")


def create_board_query(cfg, project_id, name, status_id):
    """Cria a Query (oculta) que da suporte a uma coluna do board.
    Sem ela a coluna nao renderiza na interface (queryId obrigatorio)."""
    payload = {
        "name": name, "public": True, "hidden": True,
        "_links": {
            "project": {"href": f"/api/v3/projects/{project_id}"},
            "sortBy": [{"href": "/api/v3/queries/sort_bys/manualSorting-asc"}],
        },
        "filters": [{"_links": {
            "filter": {"href": "/api/v3/queries/filters/status"},
            "operator": {"href": "/api/v3/queries/operators/="},
            "values": [{"href": f"/api/v3/statuses/{status_id}"}],
        }}],
    }
    return api(cfg, "POST", "/api/v3/queries", payload)["id"]


def find_project_boards(cfg, identifier):
    """Lista os boards (grids) ja existentes de um projeto.
    Retorna lista de (id, nome). O scope de um board e /projects/<id>/boards."""
    scope = f"/projects/{identifier}/boards"
    data = api(cfg, "GET", "/api/v3/grids?pageSize=200")
    boards = []
    for el in data.get("_embedded", {}).get("elements", []):
        href = el.get("_links", {}).get("scope", {}).get("href", "")
        if href.rstrip("/") == scope:
            boards.append((el["id"], el.get("name", "(sem nome)")))
    return boards


def cmd_boards(cfg, args):
    """Lista os boards de um projeto (id | nome)."""
    identifier = args.project or current_repo_name()
    get_project(cfg, identifier)  # valida que o projeto existe
    boards = find_project_boards(cfg, identifier)
    if not boards:
        print(f"Nenhum board em '{identifier}'. Crie com: board-setup -p {identifier}")
        return
    for bid, name in boards:
        print(f"{bid}  |  {name}")
        print(f"      {cfg['url']}/projects/{identifier}/boards/{bid}")


def cmd_board_setup(cfg, args):
    """Cria um board kanban (colunas = status) no projeto."""
    identifier = args.project or current_repo_name()
    project = get_project(cfg, identifier)
    pid = project["id"]

    # Trava anti-duplicacao: so cria board novo se nao existir nenhum.
    # Para atualizar um existente, passe --grid <id> (ou --force para criar outro).
    if not args.grid and not args.force:
        existing = find_project_boards(cfg, identifier)
        if existing:
            linhas = "\n".join(f"  - #{bid}: {name}" for bid, name in existing)
            die(f"'{identifier}' ja tem board(s):\n{linhas}\n"
                f"Para atualizar um existente: board-setup -p {identifier} --grid <id>\n"
                f"Para criar outro mesmo assim: board-setup -p {identifier} --force")

    smap = status_map(cfg)
    columns = args.columns.split(",") if args.columns else DEFAULT_KANBAN

    resolved = []
    for name in columns:
        name = name.strip()
        if name.lower() not in smap:
            die(f"Status '{name}' nao existe. Opcoes: "
                + ", ".join(v[1] for v in smap.values()))
        resolved.append(smap[name.lower()])  # (id, nome)

    if args.dry_run:
        print(f"[dry-run] Board '{args.name}' em {identifier}: "
              + " | ".join(n for _, n in resolved))
        return

    # 1) cria uma Query por coluna; 2) monta widgets referenciando queryId.
    widgets = []
    for i, (sid, sname) in enumerate(resolved):
        qid = create_board_query(cfg, pid, sname, sid)
        widgets.append({
            "_type": "GridWidget", "identifier": "work_package_query",
            "startRow": 1, "endRow": 2,
            "startColumn": i + 1, "endColumn": i + 2,
            "options": {"name": sname, "queryId": qid,
                        "filters": [{"status_id": {"operator": "=",
                                                   "values": [str(sid)]}}]},
        })

    payload = {
        "name": args.name, "rowCount": 1, "columnCount": len(widgets),
        "widgets": widgets,
        "_links": {"scope": {"href": f"/projects/{identifier}/boards"}},
    }
    if args.grid:
        grid = api(cfg, "PATCH", f"/api/v3/grids/{args.grid}", payload)
        verb = "atualizado"
    else:
        grid = api(cfg, "POST", "/api/v3/grids", payload)
        verb = "criado"
    print(f"OK: board '{grid['name']}' {verb} em {identifier} "
          f"({len(widgets)} colunas: {' | '.join(n for _, n in resolved)})")
    print(f"    {cfg['url']}/projects/{identifier}/boards/{grid['id']}")


def main():
    parser = argparse.ArgumentParser(description="Cria tarefas no OpenProject.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_create = sub.add_parser("create", help="Cria uma tarefa (work package).")
    p_create.add_argument("-p", "--project",
                          help="Identifier do projeto no OpenProject "
                               "(default: tabela openproject-projetos.json pela "
                               "--area, ou o nome do repo git).")
    p_create.add_argument("--area",
                          help="Pasta do codigo que a tarefa altera (ex.: auth/); "
                               "escolhe o projeto pela tabela. Default: cwd.")
    p_create.add_argument("-s", "--subject", required=True, help="Titulo da tarefa.")
    p_create.add_argument("-d", "--description", help="Descricao (markdown).")
    p_create.add_argument("--file", help="Arquivo .md com a descricao (substitui -d).")
    p_create.add_argument("--type", default=None, help="Tipo (default: config).")
    p_create.add_argument("--status", default=None,
                          help="Situacao (default: status inicial do projeto).")
    p_create.add_argument("--category",
                          help="Categoria do projeto, usada como tag "
                               "(ex.: LGPD). Tem que existir no projeto.")
    p_create.add_argument("--assignee", help="ID do usuario responsavel.")
    p_create.add_argument("--parent", help="ID do work package pai.")
    p_create.add_argument("--dry-run", action="store_true",
                          help="Mostra o payload sem criar.")

    sub.add_parser("projects", help="Lista projetos (identifier | name).")

    p_list = sub.add_parser("list",
                            help="Lista work packages (default: apenas abertos).")
    p_list.add_argument("-p", "--project",
                        help="Identifier do projeto (default: pasta do repo).")
    p_list.add_argument("--all", action="store_true",
                        help="Inclui os fechados.")
    p_list.add_argument("--status",
                        help="Filtra por um status especifico (ex.: 'Desenvolvido').")

    p_prio = sub.add_parser("prio", help="Seta a priority de um work package.")
    p_prio.add_argument("id", help="ID do work package (tarefa).")
    p_prio.add_argument("priority",
                        help="Baixa | Normal | Alta | Imediata.")

    p_cat = sub.add_parser("cat", help="Seta a categoria (tag) de um work package.")
    p_cat.add_argument("id", help="ID do work package (tarefa).")
    p_cat.add_argument("category", help="Nome da categoria (ex.: LGPD).")

    p_desc = sub.add_parser("desc", help="Substitui a descricao de um work package.")
    p_desc.add_argument("id", help="ID do work package (tarefa).")
    p_desc.add_argument("-d", "--description", help="Nova descricao (markdown).")
    p_desc.add_argument("--file", help="Arquivo .md com a nova descricao.")
    p_desc.add_argument("-s", "--subject", help="Novo titulo (opcional).")

    p_boards = sub.add_parser("boards", help="Lista os boards de um projeto.")
    p_boards.add_argument("-p", "--project",
                          help="Identifier do projeto (default: pasta do repo).")

    p_move = sub.add_parser("move", help="Move um card de coluna (muda o status).")
    p_move.add_argument("id", help="ID do work package (tarefa).")
    p_move.add_argument("status", help="Status/coluna destino (ex.: 'Em andamento').")
    p_move.add_argument("--assignee",
                        help="ID do responsavel a preencher se o card estiver "
                             "sem ninguem (default: default_assignee da config).")
    p_move.add_argument("--no-assign", action="store_true",
                        help="Nao preenche o responsavel ao mover.")

    p_assign = sub.add_parser("assign",
                              help="Atribui responsavel (assignee) a work packages.")
    p_assign.add_argument("ids", nargs="*", help="IDs dos work packages.")
    p_assign.add_argument("--user",
                          help="ID do usuario (default: default_assignee da config).")
    p_assign.add_argument("-p", "--project",
                          help="Limita --closed/--open a um projeto (identifier).")
    p_assign.add_argument("--closed", action="store_true",
                          help="Todos os work packages fechados sem responsavel.")
    p_assign.add_argument("--open", action="store_true",
                          help="Todos os work packages abertos sem responsavel.")
    p_assign.add_argument("--force", action="store_true",
                          help="Sobrescreve responsavel ja preenchido.")
    p_assign.add_argument("--dry-run", action="store_true",
                          help="Lista os alvos sem alterar.")

    p_reproj = sub.add_parser("reproject",
                              help="Muda o projeto de um work package.")
    p_reproj.add_argument("id", help="ID do work package (tarefa).")
    p_reproj.add_argument("-p", "--project", required=True,
                          help="Identifier do projeto destino.")

    p_board = sub.add_parser("board-setup",
                             help="Cria um board kanban no projeto.")
    p_board.add_argument("-p", "--project",
                         help="Identifier do projeto (default: pasta do repo).")
    p_board.add_argument("--name", default="Kanban", help="Nome do board.")
    p_board.add_argument("--grid",
                         help="ID de um board existente para sobrescrever "
                              "(PATCH em vez de criar novo).")
    p_board.add_argument("--columns",
                         help="Status separados por virgula (default: kanban padrao).")
    p_board.add_argument("--force", action="store_true",
                         help="Cria board novo mesmo se o projeto ja tiver um.")
    p_board.add_argument("--dry-run", action="store_true",
                         help="Mostra as colunas sem criar.")

    args = parser.parse_args()
    cfg = load_config()
    if args.command == "create" and args.type is None:
        args.type = cfg["default_type"]

    if args.command == "create":
        cmd_create(cfg, args)
    elif args.command == "projects":
        cmd_projects(cfg, args)
    elif args.command == "list":
        cmd_list(cfg, args)
    elif args.command == "prio":
        cmd_prio(cfg, args)
    elif args.command == "cat":
        cmd_cat(cfg, args)
    elif args.command == "desc":
        cmd_desc(cfg, args)
    elif args.command == "boards":
        cmd_boards(cfg, args)
    elif args.command == "move":
        cmd_move(cfg, args)
    elif args.command == "assign":
        cmd_assign(cfg, args)
    elif args.command == "reproject":
        cmd_reproject(cfg, args)
    elif args.command == "board-setup":
        cmd_board_setup(cfg, args)


if __name__ == "__main__":
    main()