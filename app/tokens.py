"""Validacao dos tokens que o usuario cadastra no perfil (Claude e GitLab/GitHub).

Cada funcao devolve (ok, mensagem); a mensagem de erro traz a dica do que corrigir.
"""
import json
import urllib.error
import urllib.request

CLAUDE_OAUTH_PREFIX = "sk-ant-oat"
CLAUDE_API_PREFIX = "sk-ant-api"


def claude_kind(token):
    """'oauth' (claude setup-token) | 'api_key' (Console) | None (formato desconhecido)."""
    if token.startswith(CLAUDE_OAUTH_PREFIX):
        return "oauth"
    if token.startswith(CLAUDE_API_PREFIX):
        return "api_key"
    return None


def _get(url, headers, timeout=20):
    req = urllib.request.Request(url, headers={"Accept": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8") or "null")


def _http_hint(code, scopes):
    if code == 401:
        return "token inválido ou expirado"
    if code == 403:
        return f"o token não tem permissão suficiente (precisa de {scopes})"
    return f"HTTP {code}"


def validate_claude(token):
    kind = claude_kind(token)
    if kind is None:
        return False, ("formato desconhecido: o token do `claude setup-token` começa com "
                       f"`{CLAUDE_OAUTH_PREFIX}` e a API key do Console com `{CLAUDE_API_PREFIX}`")
    if kind == "oauth":
        # o token de assinatura so vale para o Claude Code; ele e testado na primeira execucao
        return True, "token de assinatura salvo (é testado na primeira execução)"
    try:
        _get("https://api.anthropic.com/v1/models?limit=1",
             {"x-api-key": token, "anthropic-version": "2023-06-01"})
    except urllib.error.HTTPError as exc:
        return False, "API key recusada: " + _http_hint(exc.code, "uma key ativa")
    except (urllib.error.URLError, TimeoutError) as exc:
        return False, f"não consegui falar com a API da Anthropic: {exc}"
    return True, "API key válida"


def validate_git(host, token, gitlab_url=""):
    try:
        if host == "github":
            me = _get("https://api.github.com/user", {"Authorization": f"Bearer {token}"})
        else:
            if not gitlab_url:
                return False, "a URL do GitLab não está configurada (Configuração › GitLab)"
            me = _get(f"{gitlab_url.rstrip('/')}/api/v4/user", {"PRIVATE-TOKEN": token})
    except urllib.error.HTTPError as exc:
        scopes = "Contents e Pull requests" if host == "github" else "os escopos api e write_repository"
        return False, f"{'GitHub' if host == 'github' else 'GitLab'} recusou o token: " \
            + _http_hint(exc.code, scopes)
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        return False, f"não consegui falar com o {'GitHub' if host == 'github' else 'GitLab'}: {exc}"
    return True, f"token válido (conta {(me or {}).get('login') or (me or {}).get('username')})"
