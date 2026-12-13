"""
Security utilities: Argon2 password hashing and PyJWT access token helpers.
"""

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import jwt
from dotenv import load_dotenv
from pwdlib import PasswordHash

# Load backend/.env locally if present (never commit .env to version control)
BASE_DIR = Path(__file__).resolve().parent.parent.parent
load_dotenv(BASE_DIR / ".env")

JWT_ALGORITHM = "HS256"
DEFAULT_ACCESS_TOKEN_EXPIRE_MINUTES = 60

# Recommended Argon2id password hasher via pwdlib
_password_hasher = PasswordHash.recommended()


class MissingSecretKeyError(RuntimeError):
    """Raised when URBANFIX_SECRET_KEY is not configured in the environment."""


def get_secret_key() -> str:
    """
    Read the JWT signing secret from URBANFIX_SECRET_KEY.
    Fails safely instead of falling back to an insecure hardcoded key.
    """
    secret = os.getenv("URBANFIX_SECRET_KEY", "").strip()
    if not secret:
        raise MissingSecretKeyError(
            "URBANFIX_SECRET_KEY environment variable is not set. "
            "Configure it in your environment or backend/.env before using authentication."
        )
    return secret


def get_access_token_expire_minutes() -> int:
    """Return configured token expiration period in minutes."""
    raw = os.getenv("URBANFIX_ACCESS_TOKEN_EXPIRE_MINUTES", "").strip()
    if not raw:
        return DEFAULT_ACCESS_TOKEN_EXPIRE_MINUTES
    try:
        minutes = int(raw)
        return minutes if minutes > 0 else DEFAULT_ACCESS_TOKEN_EXPIRE_MINUTES
    except ValueError:
        return DEFAULT_ACCESS_TOKEN_EXPIRE_MINUTES


def hash_password(plain_password: str) -> str:
    """Hash a plaintext password using Argon2."""
    return _password_hasher.hash(plain_password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    """Verify a plaintext password against a stored Argon2 hash."""
    return _password_hasher.verify(plain_password, password_hash)


def create_access_token(
    user_id: int,
    role: str,
    expires_delta: Optional[timedelta] = None,
) -> tuple[str, int]:
    """
    Create a signed JWT access token containing user ID (sub), role, iat, and exp.
    Returns (encoded_jwt, expires_in_seconds).
    """
    secret_key = get_secret_key()
    now = datetime.now(timezone.utc)
    delta = expires_delta or timedelta(minutes=get_access_token_expire_minutes())
    expire_at = now + delta

    payload: dict[str, Any] = {
        "sub": str(user_id),
        "role": role,
        "iat": int(now.timestamp()),
        "exp": int(expire_at.timestamp()),
    }
    token = jwt.encode(payload, secret_key, algorithm=JWT_ALGORITHM)
    return token, int(delta.total_seconds())


def decode_access_token(token: str) -> dict[str, Any]:
    """Verify JWT signature and expiration and return decoded claims."""
    secret_key = get_secret_key()
    return jwt.decode(
        token,
        secret_key,
        algorithms=[JWT_ALGORITHM],
        options={"require": ["sub", "exp"]},
    )
