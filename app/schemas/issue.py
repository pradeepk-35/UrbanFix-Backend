"""
Pydantic schemas and reusable field validators for civic issues.

Category, severity, and status values match the options defined in frontend.html.
"""

import math
from datetime import datetime
from typing import Annotated, Literal, Optional

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

ALLOWED_CATEGORIES = ("streetlight", "pothole", "drainage", "water", "waste")
ALLOWED_STATUSES = (
    "reported",
    "verified",
    "assigned",
    "in-progress",
    "resolved",
    "confirmed",
    "reopened",
)
SEVERITY_NORMALIZATION = {
    "low": "Low",
    "moderate": "Moderate",
    "urgent": "Urgent",
}


def _normalize_lowercase(value: object) -> object:
    if isinstance(value, str):
        return value.strip().lower()
    return value


def _normalize_severity(value: object) -> object:
    if isinstance(value, str):
        cleaned = value.strip().lower()
        return SEVERITY_NORMALIZATION.get(cleaned, value.strip())
    return value


IssueCategory = Annotated[
    Literal["streetlight", "pothole", "drainage", "water", "waste"],
    BeforeValidator(_normalize_lowercase),
]
IssueSeverity = Annotated[
    Literal["Low", "Moderate", "Urgent"],
    BeforeValidator(_normalize_severity),
]
IssueStatus = Annotated[
    Literal[
        "reported",
        "verified",
        "assigned",
        "in-progress",
        "resolved",
        "confirmed",
        "reopened",
    ],
    BeforeValidator(_normalize_lowercase),
]


class IssueCreate(BaseModel):
    """
    Request schema for submitting a new civic issue report.
    Extra fields (such as reporter_id, role, or actor_id) are forbidden.
    """

    model_config = ConfigDict(extra="forbid")

    category: IssueCategory
    severity: IssueSeverity
    description: Optional[str] = Field(default=None, max_length=2000)
    landmark: str = Field(..., min_length=1, max_length=255)
    latitude: float = Field(..., ge=-90.0, le=90.0)
    longitude: float = Field(..., ge=-180.0, le=180.0)
    is_anonymous: bool = Field(default=False)

    @field_validator("landmark")
    @classmethod
    def validate_landmark(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Landmark or street name cannot be blank.")
        return cleaned

    @field_validator("description")
    @classmethod
    def clean_description(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned if cleaned else None

    @field_validator("latitude", "longitude")
    @classmethod
    def check_finite_coordinate(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("Coordinate must be a finite number.")
        return value


class IssueStatusUpdate(BaseModel):
    """
    Request schema for advancing an issue along the strict workflow state machine.
    Extra fields (such as reporter_id or role) are forbidden.
    """

    model_config = ConfigDict(extra="forbid")

    status: IssueStatus
    notes: Optional[str] = Field(default=None, max_length=2000)

    @field_validator("notes")
    @classmethod
    def clean_notes(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned if cleaned else None


class IssueVerificationUpdate(BaseModel):
    """Request schema for verifying a reported issue."""

    model_config = ConfigDict(extra="forbid")

    verification_notes: Optional[str] = Field(default=None, max_length=2000)

    @field_validator("verification_notes")
    @classmethod
    def clean_verification_notes(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned if cleaned else None


class IssueAssignmentUpdate(BaseModel):
    """Request schema for assigning or reassigning an issue."""

    model_config = ConfigDict(extra="forbid")

    assigned_to_user_id: Optional[int] = Field(default=None, gt=0, strict=True)
    assigned_crew: Optional[str] = Field(default=None, max_length=255)
    assignment_notes: Optional[str] = Field(default=None, max_length=2000)

    @field_validator("assigned_crew", "assignment_notes")
    @classmethod
    def clean_optional_text(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned if cleaned else None

    @model_validator(mode="after")
    def require_assignment_target(self) -> "IssueAssignmentUpdate":
        if self.assigned_to_user_id is None and self.assigned_crew is None:
            raise ValueError("Provide at least one of assigned_to_user_id or assigned_crew.")
        return self


class IssueResponse(BaseModel):
    """Response schema for a civic issue record."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    ticket_id: str
    category: str
    severity: str
    description: Optional[str]
    landmark: str
    latitude: float
    longitude: float
    status: str
    is_anonymous: bool
    reporter_id: Optional[int]
    verified_by_id: Optional[int]
    verified_at: Optional[datetime]
    verification_notes: Optional[str]
    assigned_to_user_id: Optional[int]
    assigned_crew: Optional[str]
    assigned_by_id: Optional[int]
    assigned_at: Optional[datetime]
    assignment_notes: Optional[str]
    reassigned_at: Optional[datetime]
    resolved_at: Optional[datetime]
    manually_escalated_at: Optional[datetime]
    upvotes: int
    created_at: datetime
    updated_at: datetime


class PublicPhotoResponse(BaseModel):
    """Public photo URL without exposing an internal filesystem path."""

    photo_type: str
    url: str
    uploaded_at: datetime


class IssueActivityResponse(BaseModel):
    """Privacy-safe public activity entry."""

    action: str
    details: str
    actor_role: str
    created_at: datetime


class PublicIssueResponse(BaseModel):
    """Public issue view that intentionally excludes reporter and user IDs."""

    ticket_id: str
    category: str
    severity: str
    description: Optional[str]
    landmark: str
    latitude: float
    longitude: float
    status: str
    is_anonymous: bool
    assigned_crew: Optional[str]
    upvotes: int
    upvoted_by_me: bool = False
    photos: list[PublicPhotoResponse] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
    verified_at: Optional[datetime]
    assigned_at: Optional[datetime]
    reassigned_at: Optional[datetime]
    resolved_at: Optional[datetime]
    manually_escalated_at: Optional[datetime]
    sla_hours: int
    hours_elapsed: float
    is_overdue: bool


class PublicIssueDetailResponse(PublicIssueResponse):
    """Public issue view with a sanitized activity history."""

    activity: list[IssueActivityResponse] = Field(default_factory=list)


class PublicIssuePage(BaseModel):
    """Paginated public issue feed."""

    items: list[PublicIssueResponse]
    total: int
    limit: int
    offset: int


class IssueVoteResponse(BaseModel):
    """Current vote state and aggregate issue vote count."""

    ticket_id: str
    upvotes: int
    upvoted: bool


class IssueAnalyticsResponse(BaseModel):
    """Aggregated issue and SLA metrics without identifying user details."""

    total_issues: int
    open_issues: int
    resolved_issues: int
    overdue_issues: int
    within_sla_percent: float
    average_resolution_hours: Optional[float]
    verified_fixes_this_month: int
    audit_events: int
    by_category: dict[str, dict[str, int]]
