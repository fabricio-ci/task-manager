"""Chave do app e cifra dos tokens dos usuarios.

A chave vem de TM_SECRET_KEY (servidor) ou, sem ela, de um arquivo gerado na primeira
subida ao lado do banco (uso local). Ela assina o cookie de sessao e deriva a chave
Fernet que cifra os tokens guardados no SQLite: trocar a chave invalida as sessoes e
torna os tokens guardados ilegiveis (cada usuario precisa cadastra-los de novo).
"""
import base64
import hashlib
import os
import secrets

from cryptography.fernet import Fernet, InvalidToken

from . import db


def secret_key():
    env = os.environ.get("TM_SECRET_KEY", "").strip()
    if env:
        return env
    path = db.DB_PATH.parent / "secret.key"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_urlsafe(48), encoding="utf-8")
    return path.read_text(encoding="utf-8").strip()


def _fernet():
    digest = hashlib.sha256(("task-manager/cofre:" + secret_key()).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(text):
    return _fernet().encrypt(text.encode("utf-8")).decode("ascii") if text else None


def decrypt(token):
    """Texto em claro, ou None (vazio, ou cifrado com outra chave)."""
    if not token:
        return None
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        return None
