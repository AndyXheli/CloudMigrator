"""Encrypts connection secrets and per-user source passwords at rest (Fernet, key from SECRET_KEY)."""
import base64
import hashlib
import json
import os

from cryptography.fernet import Fernet


def _f() -> Fernet:
    k = os.environ.get("SECRET_KEY")
    if not k:
        raise RuntimeError("SECRET_KEY environment variable is not set")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(k.encode()).digest()))


def enc(obj) -> str:
    return _f().encrypt(json.dumps(obj).encode()).decode()


def dec(s):
    if not s:
        return None
    return json.loads(_f().decrypt(s.encode()))
