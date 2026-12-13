"""
Photo SQLAlchemy ORM model for before-report and after-fix evidence images.
"""

from datetime import datetime, timezone
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

if TYPE_CHECKING:
    from app.models.issue import Issue


class Photo(Base):
    """Stores metadata and local file path for an issue's before/after photo."""

    __tablename__ = "photos"
    __table_args__ = (
        CheckConstraint(
            "photo_type IN ('before', 'after')",
            name="ck_photos_type",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    issue_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("issues.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    photo_type: Mapped[str] = mapped_column(String(20), nullable=False)
    file_path: Mapped[str] = mapped_column(String(500), nullable=False)
    uploaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    # Relationship back to the parent Issue
    issue: Mapped["Issue"] = relationship(
        "Issue",
        back_populates="photos",
    )
