"""Encryption of stored PPPoE passwords (same key derivation as app/advanced.py)."""
import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from app.config import APP_SECRET


def _fernet():
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(APP_SECRET.encode("utf-8")).digest()))


def encrypt_secret(plain):
    return _fernet().encrypt(plain.encode("utf-8")).decode("ascii")


def decrypt_secret(token):
    if not token:
        return None
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        return None
