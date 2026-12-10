"""Local account and session primitives for the multi-user Gateway."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time
import uuid
from typing import Any


PASSWORD_PREFIX = "scrypt$"
# OWASP Password Storage Cheat Sheet: Argon2id, 19 MiB, 2 iterations, parallelism 1.
ARGON2_MEMORY_KIB = 19456
ARGON2_TIME_COST = 2
ARGON2_PARALLELISM = 1
IDLE_SECONDS = 12 * 3600
LOGIN_LIMIT = 8
LOGIN_WINDOW_SECONDS = 900

try:
    from argon2 import PasswordHasher
    from argon2 import Type as Argon2Type
    from argon2.exceptions import VerificationError, VerifyMismatchError, InvalidHashError
except ImportError:  # The server install provides argon2-cffi. Tests can still verify existing scrypt hashes.
    PasswordHasher = None
    Argon2Type = None
    VerificationError = VerifyMismatchError = InvalidHashError = Exception


def _argon_hasher() -> Any:
    if PasswordHasher is None:
        return None
    return PasswordHasher(time_cost=ARGON2_TIME_COST, memory_cost=ARGON2_MEMORY_KIB, parallelism=ARGON2_PARALLELISM, hash_len=32, salt_len=16, type=Argon2Type.ID)


def hash_password(password: str) -> str:
    if len(password) < 12:
        raise ValueError("password must contain at least 12 characters")
    hasher = _argon_hasher()
    if hasher is not None:
        return hasher.hash(password)
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return PASSWORD_PREFIX + base64.urlsafe_b64encode(salt).decode() + "$" + base64.urlsafe_b64encode(digest).decode()


def verify_password(password: str, encoded: str) -> bool:
    if encoded.startswith("$argon2"):
        hasher = _argon_hasher()
        if hasher is None:
            return False
        try:
            return bool(hasher.verify(encoded, password))
        except (VerificationError, VerifyMismatchError, InvalidHashError):
            return False
    return _verify_scrypt(password, encoded)


def needs_rehash(encoded: str) -> bool:
    hasher = _argon_hasher()
    if hasher is None:
        return False
    if encoded.startswith("$argon2"):
        return bool(hasher.check_needs_rehash(encoded))
    return encoded.startswith(PASSWORD_PREFIX)


def _verify_scrypt(password: str, encoded: str) -> bool:
    try:
        prefix, salt_text, digest_text = encoded.split("$", 2)
        if prefix != PASSWORD_PREFIX[:-1]:
            return False
        salt = base64.urlsafe_b64decode(salt_text.encode())
        expected = base64.urlsafe_b64decode(digest_text.encode())
        actual = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=len(expected))
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def session_expiry(hours: int = 24) -> float:
    return time.time() + hours * 3600


def public_user(user: dict[str, Any]) -> dict[str, Any]:
    return {key: user[key] for key in ("id", "username", "display_name", "role", "status", "quota_bytes")}
