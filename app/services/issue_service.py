"""
Business logic for civic issue reports.
"""

import json
import secrets
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.issue import Issue
from app.models.issue_vote import IssueVote
from app.models.photo import Photo
from app.models.user import User
from app.schemas.issue import IssueAssignmentUpdate, IssueCreate
from app.services.audit_service import create_issue_audit_log

SLA_HOURS: dict[str, int] = {
    "streetlight": 48,
    "pothole": 72,
    "drainage": 72,
    "water": 24,
    "waste": 48,
}
OPEN_STATUSES = ("reported", "verified", "assigned", "in-progress", "reopened")

# Strict workflow state-machine transitions: current_status -> allowed next statuses
ALLOWED_STATUS_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "reported": ("verified",),
    "verified": ("assigned",),
    "assigned": ("in-progress",),
    "in-progress": ("resolved",),
    "resolved": ("confirmed", "reopened"),
    "confirmed": ("reopened",),
    "reopened": ("in-progress",),
}


class IssueNotFoundError(Exception):
    """Raised when an issue with the given ticket_id does not exist."""


class InvalidStatusTransitionError(Exception):
    """Raised when a requested status transition violates the workflow state machine."""


class AssignmentTargetNotFoundError(Exception):
    """Raised when the assigned officer does not exist."""


class InvalidAssignmentTargetError(Exception):
    """Raised when the assignment target is not an officer."""


# Unambiguous uppercase alphanumeric characters for ticket suffixes
_TICKET_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def generate_ticket_id(db: Session, max_attempts: int = 10) -> str:
    """
    Generate a unique human-readable ticket ID in the format UF-YYYYMMDD-XXXX.
    Checks the database to prevent collisions.
    """
    date_part = datetime.now(timezone.utc).strftime("%Y%m%d")

    for _ in range(max_attempts):
        suffix = "".join(secrets.choice(_TICKET_CHARS) for _ in range(4))
        candidate = f"UF-{date_part}-{suffix}"
        exists = db.query(Issue.id).filter(Issue.ticket_id == candidate).first()
        if not exists:
            return candidate

    raise RuntimeError("Unable to generate a unique ticket ID.")


def create_issue(
    db: Session,
    payload: IssueCreate,
    reporter_user_id: Optional[int] = None,
) -> Issue:
    """
    Persist a new civic issue in SQLite with server-controlled defaults.

    - Generates a unique ticket_id on the server.
    - Forces initial status to 'reported'.
    - Links authenticated reports to their user unless anonymous.
    - Unauthenticated reports are always anonymous.
    - Rolls back the transaction safely on database errors.
    """
    try:
        ticket_id = generate_ticket_id(db)
        is_anonymous = payload.is_anonymous or reporter_user_id is None
        resolved_reporter_id = None if is_anonymous else reporter_user_id

        new_issue = Issue(
            ticket_id=ticket_id,
            category=payload.category,
            severity=payload.severity,
            description=payload.description,
            landmark=payload.landmark,
            latitude=payload.latitude,
            longitude=payload.longitude,
            status="reported",
            is_anonymous=is_anonymous,
            reporter_id=resolved_reporter_id,
        )

        db.add(new_issue)
        db.flush()
        create_issue_audit_log(
            db=db,
            issue_id=new_issue.id,
            user_id=resolved_reporter_id,
            action="issue_reported",
            details=json.dumps({"anonymous": is_anonymous}, sort_keys=True),
            created_at=new_issue.created_at,
        )
        db.commit()
        db.refresh(new_issue)
        return new_issue
    except SQLAlchemyError:
        db.rollback()
        raise


def list_issues(
    db: Session,
    category: Optional[str] = None,
    severity: Optional[str] = None,
    status: Optional[str] = None,
    reporter_id_filter: Optional[int] = None,
    search: Optional[str] = None,
    limit: Optional[int] = None,
    offset: int = 0,
) -> list[Issue]:
    """
    Retrieve civic issues from SQLite sorted newest-first,
    with optional category, severity, status, and citizen-ownership filters.
    """
    query = db.query(Issue)

    if reporter_id_filter is not None:
        query = query.filter(
            Issue.reporter_id == reporter_id_filter,
            Issue.is_anonymous.is_(False),
        )
    if category is not None:
        query = query.filter(Issue.category == category)
    if severity is not None:
        query = query.filter(Issue.severity == severity)
    if status is not None:
        query = query.filter(Issue.status == status)
    if search:
        pattern = f"%{search.strip()}%"
        query = query.filter(
            or_(
                Issue.ticket_id.ilike(pattern),
                Issue.category.ilike(pattern),
                Issue.severity.ilike(pattern),
                Issue.landmark.ilike(pattern),
                Issue.description.ilike(pattern),
            )
        )

    query = query.order_by(Issue.created_at.desc(), Issue.id.desc())
    if offset:
        query = query.offset(offset)
    if limit is not None:
        query = query.limit(limit)
    return query.all()


def count_issues(
    db: Session,
    category: Optional[str] = None,
    severity: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
) -> int:
    """Count issues using the same public-feed filters used for pagination."""
    query = db.query(func.count(Issue.id))
    if category is not None:
        query = query.filter(Issue.category == category)
    if severity is not None:
        query = query.filter(Issue.severity == severity)
    if status is not None:
        query = query.filter(Issue.status == status)
    if search:
        pattern = f"%{search.strip()}%"
        query = query.filter(
            or_(
                Issue.ticket_id.ilike(pattern),
                Issue.category.ilike(pattern),
                Issue.severity.ilike(pattern),
                Issue.landmark.ilike(pattern),
                Issue.description.ilike(pattern),
            )
        )
    return int(query.scalar() or 0)


def get_issue_by_ticket_id(db: Session, ticket_id: str) -> Optional[Issue]:
    """
    Retrieve a single civic issue by exact ticket_id match.
    Returns None if no matching issue exists.
    """
    return db.query(Issue).filter(Issue.ticket_id == ticket_id).first()


def update_issue_status(
    db: Session,
    ticket_id: str,
    new_status: str,
    actor_user_id: int,
    notes: Optional[str] = None,
) -> Issue:
    """
    Transition an existing issue to a new workflow status.

    Enforces ALLOWED_STATUS_TRANSITIONS strictly, updates updated_at,
    logs the authenticated actor's user ID in AuditLog atomically,
    and rolls back on database errors.
    """
    issue = get_issue_by_ticket_id(db=db, ticket_id=ticket_id)
    if issue is None:
        raise IssueNotFoundError(f"Issue with ticket ID '{ticket_id}' was not found.")

    if new_status in ("verified", "assigned"):
        raise InvalidStatusTransitionError(
            f"Use the dedicated verification or assignment endpoint to set status to '{new_status}'."
        )
    allowed_next = ALLOWED_STATUS_TRANSITIONS.get(issue.status, ())
    if new_status not in allowed_next:
        allowed_str = ", ".join(allowed_next) if allowed_next else "none"
        raise InvalidStatusTransitionError(
            f"Invalid status transition from '{issue.status}' to '{new_status}'. "
            f"Allowed next status(es): {allowed_str}."
        )
    if new_status == "resolved":
        after_photo = (
            db.query(Photo.id)
            .filter(Photo.issue_id == issue.id, Photo.photo_type == "after")
            .first()
        )
        if after_photo is None:
            raise InvalidStatusTransitionError(
                "An after-fix photo must be uploaded before resolving an issue."
            )

    previous_status = issue.status
    now = datetime.now(timezone.utc)

    try:
        issue.status = new_status
        issue.updated_at = now
        if new_status == "resolved":
            issue.resolved_at = now
        elif new_status == "reopened":
            issue.resolved_at = None

        # Record the audit log in the same transaction as the status update.
        audit_details = json.dumps(
            {
                "previous_status": previous_status,
                "new_status": new_status,
                "notes": notes,
            },
            ensure_ascii=True,
            sort_keys=True,
        )
        create_issue_audit_log(
            db=db,
            issue_id=issue.id,
            user_id=actor_user_id,
            action="status_changed",
            details=audit_details,
            created_at=now,
        )

        db.commit()
        db.refresh(issue)
        return issue
    except Exception:
        db.rollback()
        raise


def force_escalate_issue(db: Session, ticket_id: str, actor_user_id: int) -> Issue:
    """Record an administrator's explicit escalation for an open issue."""
    issue = get_issue_by_ticket_id(db=db, ticket_id=ticket_id)
    if issue is None:
        raise IssueNotFoundError(f"Issue with ticket ID '{ticket_id}' was not found.")
    if issue.status not in OPEN_STATUSES:
        raise InvalidStatusTransitionError("Only open issues can be escalated.")
    if issue.manually_escalated_at is not None:
        return issue

    now = datetime.now(timezone.utc)
    return _save_lifecycle_action(
        db=db,
        issue=issue,
        expected_status=issue.status,
        values={"manually_escalated_at": now, "updated_at": now},
        actor_user_id=actor_user_id,
        action="sla_escalated",
        details=json.dumps({"escalated_at": now.isoformat()}, sort_keys=True),
    )


def set_issue_vote(
    db: Session,
    ticket_id: str,
    user_id: int,
    upvoted: bool,
) -> tuple[Issue, bool]:
    """Idempotently add or remove a citizen's vote and maintain the count."""
    issue = get_issue_by_ticket_id(db=db, ticket_id=ticket_id)
    if issue is None:
        raise IssueNotFoundError(f"Issue with ticket ID '{ticket_id}' was not found.")

    try:
        vote = db.get(IssueVote, (issue.id, user_id))
        if upvoted and vote is None:
            db.add(IssueVote(issue_id=issue.id, user_id=user_id))
        elif not upvoted and vote is not None:
            db.delete(vote)
        db.flush()
        vote_count = (
            db.query(func.count(IssueVote.user_id))
            .filter(IssueVote.issue_id == issue.id)
            .scalar()
        )
        db.query(Issue).filter(Issue.id == issue.id).update(
            {"upvotes": int(vote_count or 0)},
            synchronize_session=False,
        )
        db.commit()
        db.refresh(issue)
        return issue, upvoted
    except IntegrityError:
        db.rollback()
        issue = get_issue_by_ticket_id(db=db, ticket_id=ticket_id)
        if issue is None:
            raise IssueNotFoundError(f"Issue with ticket ID '{ticket_id}' was not found.")
        vote_exists = db.get(IssueVote, (issue.id, user_id)) is not None
        issue = db.get(Issue, issue.id)
        if issue is None:
            raise IssueNotFoundError(f"Issue with ticket ID '{ticket_id}' was not found.")
        return issue, vote_exists
    except SQLAlchemyError:
        db.rollback()
        raise


def issue_has_vote(db: Session, ticket_id: str, user_id: int) -> bool:
    """Return whether a citizen has voted for the requested ticket."""
    return (
        db.query(IssueVote.issue_id)
        .join(Issue, Issue.id == IssueVote.issue_id)
        .filter(Issue.ticket_id == ticket_id, IssueVote.user_id == user_id)
        .first()
        is not None
    )


def issue_sla_hours(issue: Issue) -> int:
    """Return the configured category SLA window in hours."""
    return SLA_HOURS.get(issue.category, 48)


def _validate_assigned_officer(db: Session, assigned_to_user_id: Optional[int]) -> None:
    if assigned_to_user_id is None:
        return
    target_user = db.query(User).filter(User.id == assigned_to_user_id).first()
    if target_user is None:
        raise AssignmentTargetNotFoundError("The assigned user was not found.")
    if target_user.role != "officer":
        raise InvalidAssignmentTargetError("Issues may only be assigned to officer accounts.")


def _save_lifecycle_action(
    db: Session,
    issue: Issue,
    expected_status: str,
    values: dict[str, object],
    actor_user_id: int,
    action: str,
    details: str,
) -> Issue:
    """Apply a conditional state update and its audit event in one transaction."""
    try:
        result = (
            db.query(Issue)
            .filter(Issue.id == issue.id, Issue.status == expected_status)
            .update(values, synchronize_session=False)
        )
        if result != 1:
            raise InvalidStatusTransitionError(
                f"Issue status changed before the '{action}' action could be applied."
            )

        create_issue_audit_log(
            db=db,
            issue_id=issue.id,
            user_id=actor_user_id,
            action=action,
            details=details,
            created_at=values.get("updated_at"),
        )
        db.commit()
        db.refresh(issue)
        return issue
    except Exception:
        db.rollback()
        raise


def verify_issue(
    db: Session,
    ticket_id: str,
    actor_user_id: int,
    verification_notes: Optional[str] = None,
) -> Issue:
    """Verify a reported issue and atomically record its verification event."""
    issue = get_issue_by_ticket_id(db=db, ticket_id=ticket_id)
    if issue is None:
        raise IssueNotFoundError(f"Issue with ticket ID '{ticket_id}' was not found.")
    if issue.status != "reported":
        raise InvalidStatusTransitionError(
            f"Only reported issues can be verified; current status is '{issue.status}'."
        )

    now = datetime.now(timezone.utc)
    details = json.dumps(
        {"verification_notes": verification_notes},
        ensure_ascii=True,
        sort_keys=True,
    )
    return _save_lifecycle_action(
        db=db,
        issue=issue,
        expected_status="reported",
        values={
            "status": "verified",
            "verified_by_id": actor_user_id,
            "verified_at": now,
            "verification_notes": verification_notes,
            "updated_at": now,
        },
        actor_user_id=actor_user_id,
        action="issue_verified",
        details=details,
    )


def assign_issue(
    db: Session,
    ticket_id: str,
    payload: IssueAssignmentUpdate,
    actor_user_id: int,
) -> Issue:
    """Assign a verified issue to an officer and/or crew."""
    issue = get_issue_by_ticket_id(db=db, ticket_id=ticket_id)
    if issue is None:
        raise IssueNotFoundError(f"Issue with ticket ID '{ticket_id}' was not found.")
    if issue.status != "verified":
        raise InvalidStatusTransitionError(
            f"Only verified issues can be assigned; current status is '{issue.status}'."
        )

    _validate_assigned_officer(db, payload.assigned_to_user_id)
    now = datetime.now(timezone.utc)
    assignment = {
        "assigned_to_user_id": payload.assigned_to_user_id,
        "assigned_crew": payload.assigned_crew,
        "assignment_notes": payload.assignment_notes,
    }
    return _save_lifecycle_action(
        db=db,
        issue=issue,
        expected_status="verified",
        values={
            "status": "assigned",
            **assignment,
            "assigned_by_id": actor_user_id,
            "assigned_at": now,
            "reassigned_at": None,
            "updated_at": now,
        },
        actor_user_id=actor_user_id,
        action="issue_assigned",
        details=json.dumps({"assignment": assignment}, ensure_ascii=True, sort_keys=True),
    )


def reassign_issue(
    db: Session,
    ticket_id: str,
    payload: IssueAssignmentUpdate,
    actor_user_id: int,
) -> Issue:
    """Reassign an assigned issue and preserve the previous target in its audit event."""
    issue = get_issue_by_ticket_id(db=db, ticket_id=ticket_id)
    if issue is None:
        raise IssueNotFoundError(f"Issue with ticket ID '{ticket_id}' was not found.")
    if issue.status != "assigned":
        raise InvalidStatusTransitionError(
            f"Only assigned issues can be reassigned; current status is '{issue.status}'."
        )

    _validate_assigned_officer(db, payload.assigned_to_user_id)
    now = datetime.now(timezone.utc)
    previous_assignment = {
        "assigned_to_user_id": issue.assigned_to_user_id,
        "assigned_crew": issue.assigned_crew,
        "assigned_by_id": issue.assigned_by_id,
        "assigned_at": issue.assigned_at.isoformat() if issue.assigned_at else None,
        "assignment_notes": issue.assignment_notes,
    }
    new_assignment = {
        "assigned_to_user_id": payload.assigned_to_user_id,
        "assigned_crew": payload.assigned_crew,
        "assignment_notes": payload.assignment_notes,
    }
    return _save_lifecycle_action(
        db=db,
        issue=issue,
        expected_status="assigned",
        values={
            **new_assignment,
            "assigned_by_id": actor_user_id,
            "assigned_at": now,
            "reassigned_at": now,
            "updated_at": now,
        },
        actor_user_id=actor_user_id,
        action="issue_reassigned",
        details=json.dumps(
            {
                "previous_assignment": previous_assignment,
                "new_assignment": new_assignment,
                "reassigned_at": now.isoformat(),
            },
            ensure_ascii=True,
            sort_keys=True,
        ),
    )
