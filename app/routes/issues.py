"""Issue reporting, public discovery, workflow, exports, and photo routes."""

import csv
import io
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import Response
from sqlalchemy import or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.issue import Issue
from app.models.user import User
from app.schemas.issue import (
    IssueActivityResponse,
    IssueAnalyticsResponse,
    IssueCategory,
    IssueCreate,
    IssueResponse,
    IssueSeverity,
    IssueStatus,
    IssueAssignmentUpdate,
    IssueStatusUpdate,
    IssueVerificationUpdate,
    IssueVoteResponse,
    PublicIssueDetailResponse,
    PublicIssuePage,
    PublicIssueResponse,
    PublicPhotoResponse,
)
from app.schemas.photo import PhotoResponse, PhotoType
from app.services.issue_service import (
    AssignmentTargetNotFoundError,
    InvalidAssignmentTargetError,
    InvalidStatusTransitionError,
    IssueNotFoundError,
    assign_issue,
    count_issues,
    create_issue,
    force_escalate_issue,
    get_issue_by_ticket_id,
    issue_has_vote,
    issue_sla_hours,
    list_issues,
    reassign_issue,
    set_issue_vote,
    update_issue_status,
    verify_issue,
)
from app.services.photo_service import (
    PhotoPermissionError,
    PhotoTooLargeError,
    PhotoValidationError,
    upload_issue_photo,
)
from app.services.auth_service import get_optional_current_user
from app.services.rbac import (
    require_admin,
    require_any_role,
    require_citizen,
    require_officer_or_admin,
)

router = APIRouter(prefix="/issues", tags=["Issues"])

_CLOSED_STATUSES = {"resolved", "confirmed"}
_ACTIVITY_LABELS = {
    "photo_uploaded": ("Evidence Added", "Photo evidence was added to the issue."),
    "issue_verified": ("Verified", "Issue verified by municipal staff."),
    "issue_assigned": ("Assigned", "Issue assigned to a municipal response crew."),
    "issue_reassigned": ("Reassigned", "Issue reassigned for further response."),
    "sla_escalated": ("SLA Escalated", "Issue escalated for SLA review."),
}


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _public_photo(photo) -> PublicPhotoResponse:
    filename = Path(photo.file_path).name
    return PublicPhotoResponse(
        photo_type=photo.photo_type,
        url=f"/uploads/{quote(filename)}",
        uploaded_at=photo.uploaded_at,
    )


def _public_issue(
    issue: Issue,
    current_user: Optional[User] = None,
    db: Optional[Session] = None,
) -> PublicIssueResponse:
    now = datetime.now(timezone.utc)
    elapsed = max(0.0, (now - _as_utc(issue.created_at)).total_seconds() / 3600)
    sla_hours = issue_sla_hours(issue)
    is_open = issue.status not in _CLOSED_STATUSES
    return PublicIssueResponse(
        ticket_id=issue.ticket_id,
        category=issue.category,
        severity=issue.severity,
        description=issue.description,
        landmark=issue.landmark,
        latitude=issue.latitude,
        longitude=issue.longitude,
        status=issue.status,
        is_anonymous=issue.is_anonymous,
        assigned_crew=issue.assigned_crew,
        upvotes=issue.upvotes,
        upvoted_by_me=(
            issue_has_vote(db, issue.ticket_id, current_user.id)
            if db is not None and current_user is not None and current_user.role == "citizen"
            else False
        ),
        photos=[_public_photo(photo) for photo in issue.photos],
        created_at=issue.created_at,
        updated_at=issue.updated_at,
        verified_at=issue.verified_at,
        assigned_at=issue.assigned_at,
        reassigned_at=issue.reassigned_at,
        resolved_at=issue.resolved_at,
        manually_escalated_at=issue.manually_escalated_at,
        sla_hours=sla_hours,
        hours_elapsed=round(elapsed, 2),
        is_overdue=is_open
        and (elapsed > sla_hours or issue.manually_escalated_at is not None),
    )


def _public_activity(issue: Issue) -> list[IssueActivityResponse]:
    events = [
        IssueActivityResponse(
            action="Reported",
            details="Issue submitted to UrbanFix.",
            actor_role="Citizen",
            created_at=issue.created_at,
        )
    ]
    for entry in sorted(issue.audit_logs, key=lambda audit: (audit.created_at, audit.id)):
        if entry.action == "issue_reported":
            continue
        if entry.action == "status_changed":
            action = "Status Updated"
            details = "Issue workflow status updated."
            try:
                status_data = json.loads(entry.details or "{}")
                if status_data.get("new_status"):
                    action = status_data["new_status"].replace("-", " ").title()
                    details = f"Issue status changed to {action.lower()}."
            except (TypeError, ValueError):
                pass
        else:
            action, details = _ACTIVITY_LABELS.get(
                entry.action,
                ("Activity Updated", "Issue activity recorded."),
            )
        role = entry.user.role.title() if entry.user is not None else "System"
        events.append(
            IssueActivityResponse(
                action=action,
                details=details,
                actor_role=role,
                created_at=entry.created_at,
            )
        )
    return events


def _public_export_issues(
    db: Session,
    category: Optional[str],
    severity: Optional[str],
    issue_status: Optional[str],
    search: Optional[str],
) -> list[Issue]:
    return list_issues(
        db=db,
        category=category,
        severity=severity,
        status=issue_status,
        search=search,
        limit=10000,
    )


def _csv_safe(value: object) -> object:
    if not isinstance(value, str):
        return value
    if value.lstrip()[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


@router.get(
    "",
    response_model=list[IssueResponse],
    status_code=status.HTTP_200_OK,
    summary="List civic issue reports",
)
def get_issues(
    category: Optional[IssueCategory] = Query(
        default=None,
        description="Filter by category (streetlight, pothole, drainage, water, waste)",
    ),
    severity: Optional[IssueSeverity] = Query(
        default=None,
        description="Filter by severity (Low, Moderate, Urgent)",
    ),
    issue_status: Optional[IssueStatus] = Query(
        default=None,
        alias="status",
        description="Filter by status (reported, verified, assigned, in-progress, resolved, confirmed, reopened)",
    ),
    search: Optional[str] = Query(default=None, max_length=200),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(require_any_role),
    db: Session = Depends(get_db),
) -> list[IssueResponse]:
    """
    Retrieve civic issues sorted newest first.
    - Officers and admins see all issues.
    - Citizens see only their own non-anonymous issues.
    """
    reporter_filter = current_user.id if current_user.role == "citizen" else None

    try:
        issues = list_issues(
            db=db,
            category=category,
            severity=severity,
            status=issue_status,
            reporter_id_filter=reporter_filter,
            search=search,
            limit=limit,
            offset=offset,
        )
        return [IssueResponse.model_validate(issue) for issue in issues]
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve civic issue reports.",
        ) from exc


@router.post(
    "",
    response_model=IssueResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Submit a new civic issue report",
)
def submit_issue(
    payload: IssueCreate,
    current_user: Optional[User] = Depends(get_optional_current_user),
    db: Session = Depends(get_db),
) -> IssueResponse:
    """
    Create a new civic issue report with server-generated ticket ID and
    initial status 'reported'. Assigns reporter_id from the authenticated user
    unless is_anonymous is True.
    """
    try:
        issue = create_issue(
            db=db,
            payload=payload,
            reporter_user_id=current_user.id if current_user else None,
        )
        return IssueResponse.model_validate(issue)
    except (SQLAlchemyError, RuntimeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to save civic issue report.",
        ) from exc


@router.get(
    "/public",
    response_model=PublicIssuePage,
    summary="Search the public civic issue feed",
)
def get_public_issues(
    category: Optional[IssueCategory] = Query(default=None),
    severity: Optional[IssueSeverity] = Query(default=None),
    issue_status: Optional[IssueStatus] = Query(default=None, alias="status"),
    search: Optional[str] = Query(default=None, max_length=200),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: Optional[User] = Depends(get_optional_current_user),
    db: Session = Depends(get_db),
) -> PublicIssuePage:
    """Return sanitized public issue data without reporter or account IDs."""
    try:
        issues = list_issues(
            db=db,
            category=category,
            severity=severity,
            status=issue_status,
            search=search,
            limit=limit,
            offset=offset,
        )
        total = count_issues(
            db=db,
            category=category,
            severity=severity,
            status=issue_status,
            search=search,
        )
        return PublicIssuePage(
            items=[_public_issue(issue, current_user, db) for issue in issues],
            total=total,
            limit=limit,
            offset=offset,
        )
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve public civic issues.",
        ) from exc


@router.get(
    "/public/nearby",
    response_model=list[PublicIssueResponse],
    summary="Find open issues near a map location",
)
def get_nearby_issues(
    latitude: float = Query(..., ge=-90, le=90),
    longitude: float = Query(..., ge=-180, le=180),
    category: Optional[IssueCategory] = Query(default=None),
    radius_meters: int = Query(default=500, ge=1, le=10000),
    current_user: Optional[User] = Depends(get_optional_current_user),
    db: Session = Depends(get_db),
) -> list[PublicIssueResponse]:
    """Return open reports within the requested great-circle distance."""
    try:
        lat_delta = radius_meters / 111_320
        lon_delta = min(
            180.0,
            radius_meters / max(1.0, 111_320 * abs(math.cos(math.radians(latitude)))),
        )
        query = db.query(Issue).filter(
            Issue.status.notin_(_CLOSED_STATUSES),
            Issue.latitude.between(
                max(-90.0, latitude - lat_delta),
                min(90.0, latitude + lat_delta),
            ),
        )
        if category is not None:
            query = query.filter(Issue.category == category)
        longitude_min, longitude_max = longitude - lon_delta, longitude + lon_delta
        if longitude_min < -180:
            query = query.filter(
                or_(Issue.longitude >= longitude_min + 360, Issue.longitude <= longitude_max)
            )
        elif longitude_max > 180:
            query = query.filter(
                or_(Issue.longitude >= longitude_min, Issue.longitude <= longitude_max - 360)
            )
        else:
            query = query.filter(Issue.longitude.between(longitude_min, longitude_max))
        candidates = query.all()
        nearby = []
        for issue in candidates:
            if issue.status in _CLOSED_STATUSES:
                continue
            lat1, lat2 = math.radians(latitude), math.radians(issue.latitude)
            delta_lat = lat2 - lat1
            delta_lon = math.radians(issue.longitude - longitude)
            haversine = (
                math.sin(delta_lat / 2) ** 2
                + math.cos(lat1) * math.cos(lat2) * math.sin(delta_lon / 2) ** 2
            )
            distance = 6_371_000 * 2 * math.atan2(
                math.sqrt(haversine),
                math.sqrt(max(0.0, 1 - haversine)),
            )
            if distance <= radius_meters:
                nearby.append((distance, issue))
        nearby.sort(key=lambda result: result[0])
        return [_public_issue(issue, current_user, db) for _, issue in nearby]
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to search nearby civic issues.",
        ) from exc


@router.get(
    "/public/{ticket_id}",
    response_model=PublicIssueDetailResponse,
    summary="Get sanitized public issue details and activity",
)
def get_public_issue(
    ticket_id: str,
    current_user: Optional[User] = Depends(get_optional_current_user),
    db: Session = Depends(get_db),
) -> PublicIssueDetailResponse:
    """Fetch a public tracking record with safe audit summaries."""
    try:
        issue = get_issue_by_ticket_id(db=db, ticket_id=ticket_id)
        if issue is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Issue was not found.",
            )
        response_data = _public_issue(issue, current_user, db).model_dump()
        return PublicIssueDetailResponse(
            **response_data,
            activity=_public_activity(issue),
        )
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve public issue details.",
        ) from exc


@router.get(
    "/analytics",
    response_model=IssueAnalyticsResponse,
    summary="Get public issue and SLA analytics",
)
def get_issue_analytics(db: Session = Depends(get_db)) -> IssueAnalyticsResponse:
    """Calculate aggregate issue, SLA, and resolution metrics."""
    try:
        issues = list_issues(db=db)
        now = datetime.now(timezone.utc)
        open_issues = [issue for issue in issues if issue.status not in _CLOSED_STATUSES]
        overdue = [
            issue for issue in open_issues
            if max(0.0, (now - _as_utc(issue.created_at)).total_seconds())
            > issue_sla_hours(issue) * 3600
            or issue.manually_escalated_at is not None
        ]
        resolution_hours = [
            max(0.0, (_as_utc(issue.resolved_at) - _as_utc(issue.created_at)).total_seconds() / 3600)
            for issue in issues
            if issue.resolved_at is not None
        ]
        category_stats: dict[str, dict[str, int]] = {}
        for issue in issues:
            stats = category_stats.setdefault(
                issue.category,
                {"total": 0, "open": 0, "overdue": 0},
            )
            stats["total"] += 1
            if issue.status not in _CLOSED_STATUSES:
                stats["open"] += 1
                if issue in overdue:
                    stats["overdue"] += 1

        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        verified_fixes = sum(
            1
            for issue in issues
            if issue.status in _CLOSED_STATUSES
            and issue.resolved_at is not None
            and _as_utc(issue.resolved_at) >= month_start
        )
        assessed = [
            issue for issue in issues
            if issue.resolved_at is not None or issue.status not in _CLOSED_STATUSES
        ]
        within_sla = 0
        for issue in assessed:
            end_time = _as_utc(issue.resolved_at) if issue.resolved_at else now
            elapsed_seconds = max(0.0, (end_time - _as_utc(issue.created_at)).total_seconds())
            if elapsed_seconds <= issue_sla_hours(issue) * 3600:
                within_sla += 1
        total = len(issues)
        return IssueAnalyticsResponse(
            total_issues=total,
            open_issues=len(open_issues),
            resolved_issues=total - len(open_issues),
            overdue_issues=len(overdue),
            within_sla_percent=round((within_sla / len(assessed) * 100) if assessed else 0, 1),
            average_resolution_hours=(
                round(sum(resolution_hours) / len(resolution_hours), 1)
                if resolution_hours
                else None
            ),
            verified_fixes_this_month=verified_fixes,
            audit_events=sum(len(issue.audit_logs) for issue in issues),
            by_category=category_stats,
        )
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to calculate issue analytics.",
        ) from exc


@router.get("/export.csv", summary="Export public issue data as CSV")
def export_issues_csv(
    category: Optional[IssueCategory] = Query(default=None),
    severity: Optional[IssueSeverity] = Query(default=None),
    issue_status: Optional[IssueStatus] = Query(default=None, alias="status"),
    search: Optional[str] = Query(default=None, max_length=200),
    db: Session = Depends(get_db),
) -> Response:
    """Export a privacy-safe CSV without account IDs or free-text descriptions."""
    try:
        issues = _public_export_issues(db, category, severity, issue_status, search)
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(
            [
                "ticket_id", "category", "severity", "status", "landmark",
                "latitude", "longitude", "created_at", "upvotes", "assigned_crew",
            ]
        )
        for issue in issues:
            writer.writerow(
                [
                    _csv_safe(issue.ticket_id),
                    _csv_safe(issue.category),
                    _csv_safe(issue.severity),
                    _csv_safe(issue.status),
                    _csv_safe(issue.landmark),
                    issue.latitude,
                    issue.longitude,
                    issue.created_at.isoformat(),
                    issue.upvotes,
                    _csv_safe(issue.assigned_crew or ""),
                ]
            )
        return Response(
            content=output.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="urbanfix-issues.csv"'},
        )
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to export civic issues.",
        ) from exc


@router.get("/export.geojson", summary="Export public issue locations as GeoJSON")
def export_issues_geojson(
    category: Optional[IssueCategory] = Query(default=None),
    severity: Optional[IssueSeverity] = Query(default=None),
    issue_status: Optional[IssueStatus] = Query(default=None, alias="status"),
    search: Optional[str] = Query(default=None, max_length=200),
    db: Session = Depends(get_db),
) -> dict:
    """Export privacy-safe issue points for GIS clients."""
    try:
        issues = _public_export_issues(db, category, severity, issue_status, search)
        return {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "Point",
                        "coordinates": [issue.longitude, issue.latitude],
                    },
                    "properties": {
                        "ticket_id": issue.ticket_id,
                        "category": issue.category,
                        "severity": issue.severity,
                        "status": issue.status,
                        "landmark": issue.landmark,
                        "upvotes": issue.upvotes,
                    },
                }
                for issue in issues
            ],
        }
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to export civic issue locations.",
        ) from exc


@router.get(
    "/{ticket_id}",
    response_model=IssueResponse,
    status_code=status.HTTP_200_OK,
    summary="Get a single civic issue by ticket ID",
)
def get_issue(
    ticket_id: str,
    current_user: User = Depends(require_any_role),
    db: Session = Depends(get_db),
) -> IssueResponse:
    """
    Retrieve a single civic issue by exact ticket ID.
    - Officers and admins may access any issue.
    - Citizens may access only their own non-anonymous issues.
    """
    try:
        issue = get_issue_by_ticket_id(db=db, ticket_id=ticket_id)
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve civic issue report.",
        ) from exc

    if issue is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Issue with ticket ID '{ticket_id}' was not found.",
        )

    if current_user.role == "citizen":
        if issue.is_anonymous or issue.reporter_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to view this issue.",
            )

    return IssueResponse.model_validate(issue)


@router.patch(
    "/{ticket_id}/status",
    response_model=IssueResponse,
    status_code=status.HTTP_200_OK,
    summary="Update issue workflow status (Officer/Admin only)",
)
def patch_issue_status(
    ticket_id: str,
    payload: IssueStatusUpdate,
    current_user: User = Depends(require_officer_or_admin),
    db: Session = Depends(get_db),
) -> IssueResponse:
    """
    Advance an issue along the allowed status workflow and record the
    authenticated officer or admin's user ID in AuditLog.
    """
    try:
        if payload.status in ("confirmed", "reopened"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Citizen confirmation and reopen actions use their dedicated endpoints.",
            )
        if payload.status == "verified":
            issue = verify_issue(
                db=db,
                ticket_id=ticket_id,
                actor_user_id=current_user.id,
                verification_notes=payload.notes,
            )
        else:
            issue = update_issue_status(
                db=db,
                ticket_id=ticket_id,
                new_status=payload.status,
                actor_user_id=current_user.id,
                notes=payload.notes,
            )
        return IssueResponse.model_validate(issue)
    except HTTPException:
        raise
    except IssueNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except InvalidStatusTransitionError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update issue status.",
        ) from exc


@router.patch(
    "/{ticket_id}/confirm",
    response_model=IssueResponse,
    summary="Confirm a resolved issue (Citizen only)",
)
def confirm_issue(
    ticket_id: str,
    current_user: User = Depends(require_citizen),
    db: Session = Depends(get_db),
) -> IssueResponse:
    """Allow an authenticated citizen to confirm a completed repair."""
    try:
        issue = update_issue_status(
            db=db,
            ticket_id=ticket_id,
            new_status="confirmed",
            actor_user_id=current_user.id,
            notes="Citizen confirmed the repair.",
        )
        return IssueResponse.model_validate(issue)
    except IssueNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except InvalidStatusTransitionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=500,
            detail="Failed to confirm the issue repair.",
        ) from exc


@router.patch(
    "/{ticket_id}/reopen",
    response_model=IssueResponse,
    summary="Reopen an issue (Citizen only)",
)
def reopen_issue(
    ticket_id: str,
    current_user: User = Depends(require_citizen),
    db: Session = Depends(get_db),
) -> IssueResponse:
    """Allow an authenticated citizen to report an incomplete repair."""
    try:
        issue = update_issue_status(
            db=db,
            ticket_id=ticket_id,
            new_status="reopened",
            actor_user_id=current_user.id,
            notes="Citizen requested a repair reinspection.",
        )
        return IssueResponse.model_validate(issue)
    except IssueNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except InvalidStatusTransitionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=500,
            detail="Failed to reopen the issue.",
        ) from exc


@router.put(
    "/{ticket_id}/vote",
    response_model=IssueVoteResponse,
    summary="Upvote an issue (Citizen only)",
)
def upvote_issue(
    ticket_id: str,
    current_user: User = Depends(require_citizen),
    db: Session = Depends(get_db),
) -> IssueVoteResponse:
    """Add one persistent, idempotent citizen vote to an issue."""
    return _set_vote(ticket_id, current_user, db, True)


@router.delete(
    "/{ticket_id}/vote",
    response_model=IssueVoteResponse,
    summary="Remove an issue upvote (Citizen only)",
)
def remove_issue_vote(
    ticket_id: str,
    current_user: User = Depends(require_citizen),
    db: Session = Depends(get_db),
) -> IssueVoteResponse:
    """Remove a citizen vote without allowing the aggregate count to go negative."""
    return _set_vote(ticket_id, current_user, db, False)


def _set_vote(
    ticket_id: str,
    current_user: User,
    db: Session,
    upvoted: bool,
) -> IssueVoteResponse:
    try:
        issue, vote_state = set_issue_vote(db, ticket_id, current_user.id, upvoted)
        return IssueVoteResponse(
            ticket_id=issue.ticket_id,
            upvotes=issue.upvotes,
            upvoted=vote_state,
        )
    except IssueNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=500,
            detail="Failed to update the issue vote.",
        ) from exc


@router.patch(
    "/{ticket_id}/escalate",
    response_model=IssueResponse,
    summary="Escalate an open issue (Admin only)",
)
def escalate_issue(
    ticket_id: str,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> IssueResponse:
    """Persist an administrator escalation and its audit event."""
    try:
        issue = force_escalate_issue(db, ticket_id, current_user.id)
        return IssueResponse.model_validate(issue)
    except IssueNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except InvalidStatusTransitionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=500,
            detail="Failed to escalate the issue.",
        ) from exc


@router.patch(
    "/{ticket_id}/verify",
    response_model=IssueResponse,
    status_code=status.HTTP_200_OK,
    summary="Verify a reported issue (Officer/Admin only)",
)
def patch_issue_verification(
    ticket_id: str,
    payload: IssueVerificationUpdate,
    current_user: User = Depends(require_officer_or_admin),
    db: Session = Depends(get_db),
) -> IssueResponse:
    """Verify a reported issue and record the authenticated actor."""
    try:
        issue = verify_issue(
            db=db,
            ticket_id=ticket_id,
            actor_user_id=current_user.id,
            verification_notes=payload.verification_notes,
        )
        return IssueResponse.model_validate(issue)
    except IssueNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except InvalidStatusTransitionError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to verify civic issue report.",
        ) from exc


@router.patch(
    "/{ticket_id}/assign",
    response_model=IssueResponse,
    status_code=status.HTTP_200_OK,
    summary="Assign a verified issue (Officer/Admin only)",
)
def patch_issue_assignment(
    ticket_id: str,
    payload: IssueAssignmentUpdate,
    current_user: User = Depends(require_officer_or_admin),
    db: Session = Depends(get_db),
) -> IssueResponse:
    """Assign a verified issue and record the authenticated actor."""
    try:
        issue = assign_issue(
            db=db,
            ticket_id=ticket_id,
            payload=payload,
            actor_user_id=current_user.id,
        )
        return IssueResponse.model_validate(issue)
    except IssueNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except AssignmentTargetNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except (InvalidAssignmentTargetError, InvalidStatusTransitionError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to assign civic issue report.",
        ) from exc


@router.patch(
    "/{ticket_id}/reassign",
    response_model=IssueResponse,
    status_code=status.HTTP_200_OK,
    summary="Reassign an assigned issue (Admin only)",
)
def patch_issue_reassignment(
    ticket_id: str,
    payload: IssueAssignmentUpdate,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> IssueResponse:
    """Reassign an assigned issue and preserve the prior assignment in its audit log."""
    try:
        issue = reassign_issue(
            db=db,
            ticket_id=ticket_id,
            payload=payload,
            actor_user_id=current_user.id,
        )
        return IssueResponse.model_validate(issue)
    except IssueNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except AssignmentTargetNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except (InvalidAssignmentTargetError, InvalidStatusTransitionError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to reassign civic issue report.",
        ) from exc


@router.post(
    "/{ticket_id}/photos",
    response_model=PhotoResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload before/after photo evidence",
)
async def post_issue_photo(
    ticket_id: str,
    photo_type: PhotoType = Form(..., description="Photo type: 'before' or 'after'"),
    file: UploadFile = File(..., description="JPEG, PNG, or WEBP image file (max 5 MB)"),
    current_user: User = Depends(require_any_role),
    db: Session = Depends(get_db),
) -> PhotoResponse:
    """
    Validate and upload a before-report or after-fix photo for an issue.
    - Citizens may upload 'before' photos only to their own non-anonymous issues.
    - Officers and admins may upload both 'before' and 'after' photos.
    """
    try:
        photo, resolved_ticket_id = await upload_issue_photo(
            db=db,
            ticket_id=ticket_id,
            photo_type=photo_type,
            upload_file=file,
            current_user=current_user,
        )
        return PhotoResponse(
            id=photo.id,
            issue_id=photo.issue_id,
            ticket_id=resolved_ticket_id,
            photo_type=photo.photo_type,
            filename=Path(photo.file_path).name,
            file_path=photo.file_path,
            uploaded_at=photo.uploaded_at,
        )
    except IssueNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except PhotoPermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from exc
    except PhotoTooLargeError as exc:
        raise HTTPException(
            status_code=413,
            detail=str(exc),
        ) from exc
    except PhotoValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except (SQLAlchemyError, OSError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to store uploaded photo.",
        ) from exc
