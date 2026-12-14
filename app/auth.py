"""Login pelo OpenProject (OAuth2, authorization code com PKCE) e sessao.

Pre-requisito no OpenProject: um app OAuth (Administracao > Autenticacao > Aplicativos
OAuth) confidencial, escopo api_v3, com a redirect URI <TM_BASE_URL>/auth/callback.
client_id e client_secret vem de OP_OAUTH_CLIENT_ID e OP_OAUTH_CLIENT_SECRET.

O access token do usuario (renovado pelo refresh token) e o que o Task Manager usa para
agir no OP em nome dele, inclusive em execucoes de fundo com o usuario offline.
"""
import base64
import hashlib
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import users

RENEW_BEFORE_S = 300        # renova o access token quando faltar isto para expirar
_locks = {}
_locks_guard = threading.Lock()


class AuthError(Exception):
    pass


def op_url():
    url = os.environ.get("OPENPROJECT_URL", "").strip()
    if not url:
        from . import op            # import tardio: op importa auth
        url = op.service_url()
    return url.rstrip("/")


def client():
    return (os.environ.get("OP_OAUTH_CLIENT_ID", "").strip(),
            os.environ.get("OP_OAUTH_CLIENT_SECRET", "").strip())


def configured():
    return bool(client()[0])


def admins():
    """Logins do OP que sao admin no Task Manager alem dos admins do proprio OP."""
    return {s.strip().casefold() for s in os.environ.get("TM_ADMINS", "").split(",") if s.strip()}


def redirect_uri(request):
    base = os.environ.get("TM_BASE_URL", "").strip() or str(request.base_url)
    return base.rstrip("/") + "/auth/callback"


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def login_url(request, next_path="/"):
    """URL de autorizacao no OP; state e verifier do PKCE ficam na sessao."""
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    # so caminho local: "//outro.site" ou "/\outro.site" virariam redirect para fora
    local = next_path.startswith("/") and not next_path.startswith(("//", "/\\"))
    request.session["oauth"] = {"state": state, "verifier": verifier,
                                "next": next_path if local else "/"}
    query = urllib.parse.urlencode({
        "response_type": "code", "client_id": client()[0],
        "redirect_uri": redirect_uri(request), "scope": "api_v3", "state": state,
        "code_challenge": _b64(hashlib.sha256(verifier.encode("ascii")).digest()),
        "code_challenge_method": "S256"})
    return f"{op_url()}/oauth/authorize?{query}"


def _post_token(form):
    client_id, client_secret = client()
    data = urllib.parse.urlencode({**form, "client_id": client_id,
                                   **({"client_secret": client_secret} if client_secret else {})})
    req = urllib.request.Request(f"{op_url()}/oauth/token", data=data.encode("ascii"),
                                 headers={"Accept": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail).get("error_description") or detail
        except ValueError:
            pass
        raise AuthError(f"OpenProject recusou o token (HTTP {exc.code}): {detail[:200]}")
    except (urllib.error.URLError, TimeoutError) as exc:
        raise AuthError(f"OpenProject nao respondeu: {exc}")


def _me(access):
    req = urllib.request.Request(f"{op_url()}/api/v3/users/me",
                                 headers={"Authorization": f"Bearer {access}",
                                          "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise AuthError(f"nao consegui ler o usuario no OpenProject: {exc}")


def _expiry(tokens):
    return time.time() + float(tokens.get("expires_in") or 7200)


def finish_login(request, code, state):
    """Callback do OAuth: troca o code, confere o usuario e abre a sessao."""
    pending = request.session.pop("oauth", None) or {}
    if not code or not state or state != pending.get("state"):
        raise AuthError("login expirado ou invalido: tente de novo")
    tokens = _post_token({"grant_type": "authorization_code", "code": code,
                          "redirect_uri": redirect_uri(request),
                          "code_verifier": pending["verifier"]})
    me = _me(tokens["access_token"])
    if me.get("status") not in (None, "active"):
        raise AuthError(f"usuario '{me.get('login')}' esta '{me.get('status')}' no OpenProject")
    admin = bool(me.get("admin")) or str(me.get("login", "")).casefold() in admins()
    user = users.upsert_login(me, admin, tokens["access_token"], tokens.get("refresh_token"),
                              _expiry(tokens))
    request.session.clear()
    request.session["uid"] = user["op_user_id"]
    return pending.get("next") or "/"


def _lock_for(uid):
    with _locks_guard:
        return _locks.setdefault(uid, threading.Lock())


def op_token(user):
    """Access token valido do usuario no OP, renovando se preciso. None se nao houver
    (nunca logou, ou o refresh falhou: o usuario fica marcado para reconectar)."""
    if not user:
        return None
    with _lock_for(user["op_user_id"]):
        fresh = users.get(user["op_user_id"]) or user     # outra thread pode ter renovado
        access = users.secret(fresh, "op_access_token")
        if access and (fresh.get("op_token_expira") or 0) - time.time() > RENEW_BEFORE_S:
            return access
        refresh = users.secret(fresh, "op_refresh_token")
        if not refresh or not configured():
            return access if access and (fresh.get("op_token_expira") or 0) > time.time() \
                else None
        try:
            tokens = _post_token({"grant_type": "refresh_token", "refresh_token": refresh})
        except AuthError as exc:
            users.mark_reconnect(fresh["op_user_id"], str(exc))
            return None
        users.save_tokens(fresh["op_user_id"], tokens["access_token"],
                          tokens.get("refresh_token") or refresh, _expiry(tokens))
        return tokens["access_token"]


def session_user(request):
    """Usuario logado (linha de `usuario`) ou None."""
    uid = request.session.get("uid")
    user = users.get(uid) if uid else None
    return user if user and user["ativo"] else None
