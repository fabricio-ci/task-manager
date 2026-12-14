"""Toda rota exige login (app/auth.py). Os testes de fluxo entram como um admin de teste;
os testes de login e permissao trocam o usuario com o fixture `login_as`."""
import pytest

from app import auth

TEST_ADMIN = {"op_user_id": 9000, "login": "admin.teste", "nome": "Admin Teste", "email": "",
              "admin": 1, "ativo": 1, "reconectar": None, "claude_token": None,
              "claude_token_tipo": None, "git_host": None, "git_token": None, "git_nome": "",
              "git_email": "", "op_access_token": None, "op_refresh_token": None,
              "op_token_expira": None}


@pytest.fixture(autouse=True)
def _logged_admin(monkeypatch):
    state = {"user": TEST_ADMIN}
    monkeypatch.setattr(auth, "session_user", lambda request: state["user"])
    return state


@pytest.fixture
def login_as(_logged_admin):
    def set_user(user):
        _logged_admin["user"] = user
    return set_user
