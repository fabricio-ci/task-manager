"""Estado local do Task Manager (SQLite).

O OpenProject continua sendo a fonte da verdade das tasks; aqui ficam a fila,
as areas de codigo, as execucoes do agente e a timeline de eventos.
"""
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .config import ROOT

DB_PATH = Path(os.environ.get("TASK_MANAGER_DB", ROOT / "data" / "task-manager.db"))

# backlog -> fila -> executando -> mr_aberto -> mergeada ; + falhou, fechada
# aguardando = o agente parou com uma pergunta para o dev; a resposta retoma a execucao
ACTIVE_STATES = ("executando", "aguardando", "mr_aberto")   # seguram as areas da task
STATES = ("backlog", "fila", "executando", "aguardando", "mr_aberto", "mergeada", "falhou",
          "fechada")

SCHEMA = """
CREATE TABLE IF NOT EXISTS task (
    op_id          INTEGER PRIMARY KEY,
    project        TEXT NOT NULL,
    subject        TEXT NOT NULL,
    description    TEXT DEFAULT '',
    priority       TEXT DEFAULT '',
    op_status      TEXT DEFAULT '',
    assignee       TEXT DEFAULT '',      -- nome do responsavel no OpenProject
    queue_pos      REAL DEFAULT 0,
    state          TEXT NOT NULL DEFAULT 'backlog',
    dispatch_mode  TEXT,                 -- NULL = herda modo_padrao
    block_reason   TEXT,                 -- NULL em 'fila' = liberada
    areas_status   TEXT NOT NULL DEFAULT 'pendente',  -- pendente|estimando|ok|erro
    branch         TEXT,
    worktree_path  TEXT,
    mr_url         TEXT,
    alert          TEXT,
    last_error     TEXT,
    created_at     TEXT,
    updated_at     TEXT,
    merged_at      TEXT,
    grupo_de       INTEGER,              -- NULL = avulsa ou lider; senao, op_id do lider
    pipeline       TEXT,                 -- JSON do pipeline do MR (so no lider); ver hosts
    perguntas      TEXT,                 -- JSON das perguntas do agente ao dev ('aguardando')
    verificacao    TEXT,                 -- JSON do ultimo comando de verificacao do projeto
    links          TEXT,                 -- JSON: pastas do worktree que sao link para o repo
    conflito       TEXT,                 -- JSON: arquivos em conflito do MR com a base
    revisao        TEXT,                 -- JSON da ultima revisao independente da entrega
    pipe_auto      TEXT,                 -- JSON: correcoes automaticas do pipeline ja feitas
    parent_id      INTEGER,              -- task pai na hierarquia do OpenProject (NULL = sem pai)
    parent_subject TEXT DEFAULT ''       -- titulo do pai (ele pode nao estar no Task Manager)
);
CREATE TABLE IF NOT EXISTS area (
    id       INTEGER PRIMARY KEY,
    task_id  INTEGER NOT NULL REFERENCES task(op_id) ON DELETE CASCADE,
    path     TEXT NOT NULL,
    origem   TEXT NOT NULL,              -- claude | manual | diff
    nota     TEXT DEFAULT '',
    UNIQUE (task_id, path)
);
CREATE TABLE IF NOT EXISTS dep (
    task_id        INTEGER NOT NULL REFERENCES task(op_id) ON DELETE CASCADE,
    depende_de     INTEGER NOT NULL,
    rel_id         INTEGER,              -- id da relacao no OpenProject
    subject        TEXT DEFAULT '',
    satisfeito_op  INTEGER DEFAULT 0,    -- predecessora fechada no OP
    PRIMARY KEY (task_id, depende_de)
);
CREATE TABLE IF NOT EXISTS run (
    id           INTEGER PRIMARY KEY,
    task_id      INTEGER NOT NULL REFERENCES task(op_id) ON DELETE CASCADE,
    kind         TEXT NOT NULL,          -- agente | terminal | areas
    started_at   TEXT,
    finished_at  TEXT,
    exit_code    INTEGER,
    pid          INTEGER,
    session_id   TEXT,
    cost_usd     REAL,
    log_path     TEXT,
    result       TEXT
);
CREATE TABLE IF NOT EXISTS event (
    id       INTEGER PRIMARY KEY,
    task_id  INTEGER,
    at       TEXT NOT NULL,
    kind     TEXT NOT NULL,              -- info | estado | alerta | erro
    msg      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_event_task ON event(task_id, id);
-- console: conversas com o agente sobre as tasks
CREATE TABLE IF NOT EXISTS chat (
    id          INTEGER PRIMARY KEY,
    created_at  TEXT,
    title       TEXT DEFAULT '',
    project     TEXT,                    -- NULL = todos os projetos
    session_id  TEXT                     -- sessao do Claude, retomada a cada mensagem
);
CREATE TABLE IF NOT EXISTS chat_msg (
    id        INTEGER PRIMARY KEY,
    chat_id   INTEGER NOT NULL REFERENCES chat(id) ON DELETE CASCADE,
    at        TEXT NOT NULL,
    role      TEXT NOT NULL,             -- user | assistant | erro
    text      TEXT NOT NULL,
    acoes     TEXT,                      -- JSON: acoes propostas (+ status de cada uma)
    log_path  TEXT,                      -- stream-json do turno (na mensagem do usuario)
    cost_usd  REAL
);
CREATE INDEX IF NOT EXISTS ix_chat_msg ON chat_msg(chat_id, id);
-- usuarios: o login e pelo OpenProject (OAuth2); aqui fica o vinculo e o cofre dos tokens.
-- As colunas de token guardam texto cifrado (app/cofre.py), nunca o token em claro.
CREATE TABLE IF NOT EXISTS usuario (
    op_user_id        INTEGER PRIMARY KEY,   -- id do usuario no OpenProject
    login             TEXT NOT NULL,
    nome              TEXT DEFAULT '',
    email             TEXT DEFAULT '',
    admin             INTEGER NOT NULL DEFAULT 0,
    ativo             INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT,
    last_login_at     TEXT,
    op_access_token   TEXT,
    op_refresh_token  TEXT,
    op_token_expira   REAL,                  -- epoch em que o access token expira
    reconectar        TEXT,                  -- motivo de o refresh ter falhado (NULL = ok)
    claude_token      TEXT,
    claude_token_tipo TEXT,                  -- oauth (claude setup-token) | api_key
    git_host          TEXT,                  -- gitlab | github
    git_token         TEXT,
    git_nome          TEXT DEFAULT '',
    git_email         TEXT DEFAULT ''
);
"""

# Colunas criadas depois da primeira versao: (tabela, coluna, definicao).
MIGRATIONS = [
    ("task", "grupo_de", "INTEGER"),
    ("task", "assignee", "TEXT DEFAULT ''"),
    ("task", "pipeline", "TEXT"),
    ("task", "perguntas", "TEXT"),      # JSON {"em", "itens": [{pergunta, opcoes, padrao}]}
    ("task", "verificacao", "TEXT"),    # JSON do ultimo comando de verificacao (check_cmd)
    ("task", "links", "TEXT"),          # JSON: pastas do worktree que sao link para o repo
    ("task", "conflito", "TEXT"),       # JSON: arquivos em conflito do MR com a base
    ("task", "revisao", "TEXT"),        # JSON da ultima revisao independente
    ("task", "pipe_auto", "TEXT"),      # JSON: correcoes automaticas do pipeline ja feitas
    ("task", "parent_id", "INTEGER"),   # pai na hierarquia do OpenProject
    ("task", "parent_subject", "TEXT DEFAULT ''"),
    ("task", "assignee_id", "INTEGER"),  # id do responsavel no OpenProject (visibilidade)
    ("task", "owner_id", "INTEGER"),     # usuario que disparou a execucao (credenciais dela)
    ("task", "queued_by", "INTEGER"),    # usuario que pos na fila (estimativa de areas)
    ("run", "user_id", "INTEGER"),       # usuario em nome de quem a execucao rodou
    ("chat", "user_id", "INTEGER"),      # dono da conversa do console
]

# Grupo = tasks implementadas juntas no mesmo branch/MR. O lider representa o
# grupo na fila e na execucao; estes campos dele sao espelhados nos membros.
GROUP_FIELDS = ("state", "branch", "worktree_path", "mr_url", "last_error", "merged_at")
# Estados em que o grupo ainda pode ser montado/desfeito (sem branch em andamento).
GROUP_EDIT_STATES = ("backlog", "fila", "falhou")


class GroupError(Exception):
    pass


def now():
    return datetime.now().isoformat(timespec="seconds")


def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def tx():
    """Conexao com transacao: commit no fim, rollback em excecao."""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def init():
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        for table, col, ddl in MIGRATIONS:
            cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    finally:
        conn.close()


def query(sql, params=()):
    conn = connect()
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def one(sql, params=()):
    rows = query(sql, params)
    return rows[0] if rows else None


def get_task(op_id):
    return one("SELECT * FROM task WHERE op_id = ?", (op_id,))


def can_see(user, task):
    """O usuario ve a task? Admin ve tudo; o dev ve as dele (responsavel no OP ou quem
    disparou a execucao) e as que ainda estao sem responsavel."""
    if user is None or user.get("admin"):
        return True
    return task.get("assignee_id") in (None, user["op_user_id"]) \
        or task.get("owner_id") == user["op_user_id"]


def visible_ids(user, tasks):
    """op_ids visiveis de `tasks`; num grupo, o lider e os membros aparecem juntos se
    qualquer um deles for visivel."""
    seen = {t["op_id"] for t in tasks if can_see(user, t)}
    leads = {t["grupo_de"] or t["op_id"] for t in tasks if t["op_id"] in seen}
    return seen | leads | {t["op_id"] for t in tasks if t["grupo_de"] in leads}


def json_of(task, col):
    """Coluna JSON da task (dict) ou None."""
    try:
        data = json.loads(task.get(col) or "null")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def conflict_of(task):
    """Arquivos em conflito do MR da task com a branch base (lista; vazia = sem conflito)."""
    try:
        data = json.loads(task.get("conflito") or "[]")
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def pipeline_of(task):
    """Pipeline do MR da task (dict) ou None."""
    return json_of(task, "pipeline")


def log_event(conn, task_id, kind, msg):
    conn.execute("INSERT INTO event (task_id, at, kind, msg) VALUES (?, ?, ?, ?)",
                 (task_id, now(), kind, msg))


def update_task(conn, op_id, **fields):
    """Atualiza a task; os GROUP_FIELDS tambem vao para os membros do grupo dela."""
    fields["updated_at"] = now()
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE task SET {cols} WHERE op_id = ?", (*fields.values(), op_id))
    shared = {k: v for k, v in fields.items() if k in GROUP_FIELDS or k == "updated_at"}
    if len(shared) > 1:
        cols = ", ".join(f"{k} = ?" for k in shared)
        conn.execute(f"UPDATE task SET {cols} WHERE grupo_de = ?", (*shared.values(), op_id))


def set_state(conn, op_id, state, msg=None, **fields):
    """Muda o estado (do grupo inteiro, se for lider) e registra na timeline."""
    assert state in STATES, state
    cur = conn.execute("SELECT state FROM task WHERE op_id = ?", (op_id,)).fetchone()
    update_task(conn, op_id, state=state, **fields)
    if cur and cur["state"] != state:
        log_event(conn, op_id, "estado",
                  f"{cur['state']} -> {state}" + (f": {msg}" if msg else ""))
        for m in member_ids(conn, op_id):
            log_event(conn, m, "estado", f"{cur['state']} -> {state} (grupo de #{op_id})")
    elif msg:
        log_event(conn, op_id, "info", msg)


# --- grupos ------------------------------------------------------------------

def lead_of(op_id):
    """op_id do lider do grupo da task (a propria task, se avulsa ou lider)."""
    task = get_task(op_id)
    return task["grupo_de"] if task and task["grupo_de"] else op_id


def member_ids(conn, lead_id):
    return [r["op_id"] for r in conn.execute(
        "SELECT op_id FROM task WHERE grupo_de = ? ORDER BY op_id", (lead_id,))]


def group_ids(conn, lead_id):
    return [lead_id, *member_ids(conn, lead_id)]


def join_group(conn, op_id, other_id):
    """Coloca a task `op_id` (com o grupo dela, se tiver) no grupo de `other_id`."""
    task = conn.execute("SELECT * FROM task WHERE op_id = ?", (op_id,)).fetchone()
    other = conn.execute("SELECT * FROM task WHERE op_id = ?", (other_id,)).fetchone()
    if not task or not other:
        raise GroupError(f"task #{other_id if task else op_id} nao esta no Task Manager")
    lead_id = other["grupo_de"] or other["op_id"]
    lead = conn.execute("SELECT * FROM task WHERE op_id = ?", (lead_id,)).fetchone()
    if (task["grupo_de"] or op_id) == lead_id:
        raise GroupError(f"#{op_id} ja esta no grupo de #{lead_id}")
    if task["grupo_de"]:
        raise GroupError(f"#{op_id} ja esta no grupo de #{task['grupo_de']}: tire-a de la antes")
    if task["project"] != lead["project"]:
        raise GroupError("so da para agrupar tasks do mesmo projeto (mesmo repo)")
    for t in (task, lead):
        if t["state"] not in GROUP_EDIT_STATES:
            raise GroupError(f"#{t['op_id']} esta em '{t['state']}'")
    if task["worktree_path"]:
        raise GroupError(f"#{op_id} tem worktree proprio: remova-o antes de agrupar")
    moving = group_ids(conn, op_id)
    conn.execute(
        f"UPDATE task SET grupo_de = ?, block_reason = NULL "
        f"WHERE op_id IN ({','.join('?' * len(moving))})", (lead_id, *moving))
    for m in moving:
        update_task(conn, m, **{k: lead[k] for k in GROUP_FIELDS})
        log_event(conn, m, "info", f"agrupada com #{lead_id}: mesmo branch e MR")
    log_event(conn, lead_id, "info",
              "grupo: " + ", ".join(f"#{m}" for m in moving) + " implementadas junto")


def leave_group(conn, op_id):
    """Tira a task do grupo. Se for o lider, o grupo inteiro e desfeito."""
    task = conn.execute("SELECT * FROM task WHERE op_id = ?", (op_id,)).fetchone()
    lead_id = task["grupo_de"] or op_id
    lead = conn.execute("SELECT state FROM task WHERE op_id = ?", (lead_id,)).fetchone()
    if lead["state"] not in GROUP_EDIT_STATES:
        raise GroupError(f"o grupo de #{lead_id} esta em '{lead['state']}'")
    leaving = member_ids(conn, lead_id) if op_id == lead_id else [op_id]
    for m in leaving:
        conn.execute("UPDATE task SET grupo_de = NULL WHERE op_id = ?", (m,))
        # branch/worktree/MR sao do lider: a task sai limpa
        update_task(conn, m, state="backlog" if lead["state"] == "backlog" else "fila",
                    branch=None, worktree_path=None, mr_url=None, last_error=None,
                    merged_at=None)
        log_event(conn, m, "info", f"saiu do grupo de #{lead_id}")
    if leaving:
        log_event(conn, lead_id, "info",
                  "grupo: " + ", ".join(f"#{m}" for m in leaving) + " saiu")


def promote_member(conn, lead_id):
    """O lider deixa o grupo (ex.: fechado no OP) e o proximo membro assume."""
    members = member_ids(conn, lead_id)
    if not members:
        return None
    new = members[0]
    lead = conn.execute("SELECT queue_pos, dispatch_mode FROM task WHERE op_id = ?",
                        (lead_id,)).fetchone()
    conn.execute("UPDATE task SET grupo_de = NULL, queue_pos = ?, dispatch_mode = ? "
                 "WHERE op_id = ?", (lead["queue_pos"], lead["dispatch_mode"], new))
    conn.execute("UPDATE task SET grupo_de = ? WHERE grupo_de = ?", (new, lead_id))
    log_event(conn, new, "info", f"assumiu a lideranca do grupo (#{lead_id} saiu)")
    return new


def areas_of(conn, op_id):
    return [r["path"] for r in conn.execute(
        "SELECT path FROM area WHERE task_id = ? ORDER BY path", (op_id,))]
