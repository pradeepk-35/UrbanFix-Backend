"""
Authentication business logic and FastAPI current-user dependency.
"""

from typing import Optional

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.user import User
from app.schemas.auth import UserRegister
from app.services.security import (
    MissingSecretKeyError,
    decode_access_token,
    hash_password,
    verify_password,
)

# auto_error=False allows returning consistent 401 Unauthorized when header is missing
bearer_scheme = HTTPBearer(auto_error=False)


class DuplicateEmailError(Exception):
    """Raised when registering with an email that already exists."""


class InvalidCredentialsError(Exception):
    """Raised when email or password verification fails."""


def register_citizen(db: Session, payload: UserRegister) -> User:
    """
    Register a new citizen account.
    - Role is always forced to 'citizen' on the server.
    - Passwords are stored strictly as Argon2 hashes.
    """
    existing = db.query(User).filter(User.email == payload.email).first()
    if existing is not None:
        raise DuplicateEmailError("An account with this email already exists.")

    try:
        user = User(
            full_name=payload.full_name,
            email=payload.email,
            password_hash=hash_password(payload.password),
            role="citizen",
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return user
    except IntegrityError as exc:
        db.rollback()
        raise DuplicateEmailError("An account with this email already exists.") from exc
    except SQLAlchemyError:
        db.rollback()
        raise


def authenticate_user(db: Session, email: str, password: str) -> User:
    """Verify email and password against SQLite and return the User if valid."""
    user = db.query(User).filter(User.email == email).first()
    if user is None or not verify_password(password, user.password_hash):
        raise InvalidCredentialsError("Invalid email or password.")
    return user


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    """
    Validate the Bearer JWT token and load the current User from SQLite.

    Uses the live database user record (including its current database role)
    rather than blindly trusting the role claim inside the token.
    """
    auth_error = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired authentication credentials.",
        headers={"WWW-Authenticate": "Bearer"},
    )

    if credentials is None or credentials.scheme.lower() != "bearer" or not credentials.credentials:
        raise auth_error

    try:
        claims = decode_access_token(credentials.credentials)
        user_id = int(claims["sub"])
    except MissingSecretKeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Server authentication configuration is incomplete.",
        ) from exc
    except (jwt.InvalidTokenError, KeyError, TypeError, ValueError) as exc:
        raise auth_error from exc

    user = db.query(User).filter(User.id == user_id).first()
    if user is None:
        raise auth_error

    return user


def get_optional_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> Optional[User]:
    """Load a valid bearer user when supplied, otherwise allow public access."""
    if credentials is None:
        return None
    return get_current_user(credentials=credentials, db=db)
