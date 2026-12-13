"""
Audit logging service for recording immutable issue lifecycle events.
"""

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app.models.audit_log import AuditLog


def create_status_audit_log(
    db: Session,
    issue_id: int,
    previous_status: str,
    new_status: str,
    user_id: Optional[int] = None,
    created_at: Optional[datetime] = None,
) -> AuditLog:
    """
    Stage an AuditLog entry for an issue status transition in the active session.

    Note: This function intentionally does NOT call db.commit() so the caller can
    commit the status update and audit record atomically in a single transaction.
    """
    timestamp = created_at or datetime.now(timezone.utc)

    return create_issue_audit_log(
        db=db,
        issue_id=issue_id,
        user_id=user_id,
        action="status_changed",
        details=f"Status changed from '{previous_status}' to '{new_status}'.",
        created_at=timestamp,
    )


def create_issue_audit_log(
    db: Session,
    issue_id: int,
    user_id: Optional[int],
    action: str,
    details: Optional[str] = None,
    created_at: Optional[datetime] = None,
) -> AuditLog:
    """Stage an issue lifecycle audit entry in the active transaction."""
    audit_entry = AuditLog(
        issue_id=issue_id,
        user_id=user_id,
        action=action,
        details=details,
        created_at=created_at or datetime.now(timezone.utc),
    )
    db.add(audit_entry)
    return audit_entry
