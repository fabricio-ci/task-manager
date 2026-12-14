"""Usuarios e a identidade em nome de quem cada coisa roda.

O login e pelo OpenProject (app/auth.py); a tabela `usuario` guarda o vinculo com o
usuario do OP e os tokens dele, cifrados (app/cofre.py).

A identidade corrente fica num ContextVar: a requisicao web roda "agindo como" quem
esta logado, e cada thread de fundo (agente, console, estimativa de areas, merge) entra
"agindo como" o dono da task. Quem chama o OpenProject (app/op.py), o git
(app/gitutil.py) e o Claude (runner, console, areas) consulta essa identidade, em vez
de o usuario ser passado de funcao em funcao.

No modo servidor, os processos filhos (claude, git, gh, glab) recebem um ambiente com
as credenciais do usuario e um CLAUDE_CONFIG_DIR so dele. No modo local herdam o
ambiente da maquina (login do Claude Code, credenciais do git do proprio dev).
"""
import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from . import cofre, config, db

SECRET_COLS = ("op_access_token", "op_refresh_token", "claude_token", "git_token")
ASKPASS = Path(__file__).with_name("git_askpass.sh")
# variaveis de credencial do ambiente do servidor que nao vazam para a execucao de um usuario
_CRED_VARS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "TM_GIT_TOKEN", "GITLAB_TOKEN",
              "GH_TOKEN", "GITHUB_TOKEN")

_current = ContextVar("tm_usuario", default=None)
_UNSET = object()


def get(uid):
    return db.one("SELECT * FROM usuario WHERE op_user_id = ?", (uid,)) if uid else None


def list_all():
    return db.query("SELECT * FROM usuario ORDER BY nome, login")


def upsert_login(me, admin, access, refresh, expira):
    """Cria ou atualiza o usuario a partir do /users/me do OP, com os tokens do login."""
    nome, email = me.get("name") or me["login"], me.get("email") or ""
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO usuario (op_user_id, login, nome, email, admin, ativo, created_at, "
            "git_nome, git_email) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?) "
            "ON CONFLICT(op_user_id) DO UPDATE SET login = excluded.login, nome = excluded.nome, "
            "email = excluded.email, admin = excluded.admin, ativo = 1",
            (me["id"], me["login"], nome, email, int(bool(admin)), db.now(), nome, email))
        conn.execute("UPDATE usuario SET last_login_at = ? WHERE op_user_id = ?",
                     (db.now(), me["id"]))
        save_tokens(me["id"], access, refresh, expira, conn)
    return get(me["id"])


def save_tokens(uid, access, refresh, expira, conn=None):
    sql = ("UPDATE usuario SET op_access_token = ?, op_refresh_token = ?, op_token_expira = ?, "
           "reconectar = NULL WHERE op_user_id = ?")
    params = (cofre.encrypt(access), cofre.encrypt(refresh), expira, uid)
    if conn is not None:
        conn.execute(sql, params)
        return
    with db.tx() as c:
        c.execute(sql, params)


def mark_reconnect(uid, motivo):
    with db.tx() as conn:
        conn.execute("UPDATE usuario SET reconectar = ? WHERE op_user_id = ?", (motivo, uid))


def save_profile(uid, **fields):
    """Grava campos do perfil; os de SECRET_COLS sao cifrados (None apaga)."""
    if not fields:
        return
    values = {k: cofre.encrypt(v) if k in SECRET_COLS and v else v for k, v in fields.items()}
    with db.tx() as conn:
        conn.execute(f"UPDATE usuario SET {', '.join(f'{k} = ?' for k in values)} "
                     "WHERE op_user_id = ?", (*values.values(), uid))


def secret(user, col):
    return cofre.decrypt((user or {}).get(col))


def missing(user):
    """O que falta no perfil para o usuario disparar uma execucao no servidor."""
    if not user:
        return ["login"]
    out = []
    if not secret(user, "claude_token"):
        out.append("credencial do Claude")
    if not secret(user, "git_token"):
        out.append("token do GitLab/GitHub")
    return out


def masked(user, col):
    """'configurado (...abcd)' para a tela; nunca o token."""
    value = secret(user, col)
    return f"…{value[-4:]}" if value else None


# --- identidade corrente -----------------------------------------------------

@contextmanager
def acting_as(user):
    token = _current.set(user)
    try:
        yield user
    finally:
        _current.reset(token)


def current():
    return _current.get()


def git_token():
    """Token do Git do usuario corrente (API do GitLab/GitHub), se houver."""
    return secret(current(), "git_token")


def user_dir(user):
    return db.DB_PATH.parent / "users" / str(int(user["op_user_id"]))


def subprocess_env(user=_UNSET):
    """Ambiente dos processos filhos em nome de `user` (padrao: o corrente).

    None = herdar o ambiente do servidor: modo local, ou nenhum usuario em contexto."""
    user = current() if user is _UNSET else user
    if not config.server_mode() or not user:
        return None
    env = {k: v for k, v in os.environ.items() if k not in _CRED_VARS}
    claude_dir = user_dir(user) / "claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    env["CLAUDE_CONFIG_DIR"] = str(claude_dir)       # sessoes (--resume) separadas por usuario
    claude = secret(user, "claude_token")
    if claude:
        var = "ANTHROPIC_API_KEY" if user.get("claude_token_tipo") == "api_key" \
            else "CLAUDE_CODE_OAUTH_TOKEN"
        env[var] = claude
    git = secret(user, "git_token")
    if git:
        env["TM_GIT_TOKEN"] = git
        env["GH_TOKEN" if user.get("git_host") == "github" else "GITLAB_TOKEN"] = git
        env["GIT_ASKPASS"] = str(ASKPASS)
        env["GIT_TERMINAL_PROMPT"] = "0"
        # nenhum credential helper da imagem responde no lugar do token do usuario
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="credential.helper",
                   GIT_CONFIG_VALUE_0="")
    name = user.get("git_nome") or user.get("nome") or user["login"]
    email = user.get("git_email") or user.get("email") or ""
    env.update(GIT_AUTHOR_NAME=name, GIT_COMMITTER_NAME=name)
    if email:
        env.update(GIT_AUTHOR_EMAIL=email, GIT_COMMITTER_EMAIL=email)
    return env


def claude_config_dir():
    """CLAUDE_CONFIG_DIR das execucoes do usuario corrente (None = o padrao da maquina)."""
    env = subprocess_env()
    return Path(env["CLAUDE_CONFIG_DIR"]) if env else None
