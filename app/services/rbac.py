"""
Centralized Role-Based Access Control (RBAC) dependencies for UrbanFix.

All role checks rely on the live User record loaded from SQLite by
get_current_user(), never on client-supplied roles or stale token claims.
"""

from typing import Callable

from fastapi import Depends, HTTPException, status

from app.models.user import User
from app.services.auth_service import get_current_user

# Reuse get_current_user as the canonical authenticated-user dependency
require_authenticated_user = get_current_user


def require_roles(*allowed_roles: str) -> Callable[[User], User]:
    """
    Create a FastAPI dependency that verifies the authenticated database user
    holds one of the specified roles.
    """

    def _role_guard(current_user: User = Depends(get_current_user)) -> User:
        if current_user.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to perform this action.",
            )
        return current_user

    return _role_guard


require_citizen = require_roles("citizen")
require_officer = require_roles("officer")
require_admin = require_roles("admin")
require_officer_or_admin = require_roles("officer", "admin")
require_any_role = require_roles("citizen", "officer", "admin")
