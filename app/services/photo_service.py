"""
Business logic for validating, storing, and persisting issue photos.
"""

from io import BytesIO
from pathlib import Path
from typing import Optional
from uuid import uuid4

from fastapi import UploadFile
from PIL import Image, UnidentifiedImageError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.photo import Photo
from app.models.user import User
from app.services.audit_service import create_issue_audit_log
from app.services.issue_service import IssueNotFoundError, get_issue_by_ticket_id

# Maximum allowed file size: 5 MB
MAX_PHOTO_SIZE_BYTES = 5 * 1024 * 1024
MAX_PHOTO_PIXELS = 20_000_000

# Whitelist mapping from Pillow-verified image format to safe file extension
ALLOWED_IMAGE_FORMATS: dict[str, str] = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "WEBP": ".webp",
}

BASE_DIR = Path(__file__).resolve().parent.parent.parent
UPLOADS_DIR = (BASE_DIR / "uploads").resolve()


class PhotoValidationError(Exception):
    """Raised when an uploaded file fails image format or content validation."""


class PhotoTooLargeError(Exception):
    """Raised when an uploaded file exceeds the 5 MB size limit."""


class PhotoPermissionError(Exception):
    """Raised when the authenticated user lacks permission to upload this photo."""


def _validate_image_bytes(raw_bytes: bytes) -> str:
    """
    Validate actual image content using Pillow (ignoring filename & client MIME).
    Returns the safe canonical file extension (.jpg, .png, or .webp).
    """
    if not raw_bytes:
        raise PhotoValidationError("Uploaded file is empty.")

    try:
        # Pass 1: inspect header & verify structural integrity
        with Image.open(BytesIO(raw_bytes)) as img:
            img_format = (img.format or "").upper()
            if img_format not in ALLOWED_IMAGE_FORMATS:
                raise PhotoValidationError(
                    "Unsupported image format. Only JPEG, PNG, and WEBP images are allowed."
                )
            if img.width * img.height > MAX_PHOTO_PIXELS:
                raise PhotoValidationError("Image dimensions exceed the allowed limit.")
            img.verify()

        # Pass 2: decode full pixel data to catch truncated or corrupted payloads
        with Image.open(BytesIO(raw_bytes)) as img:
            img.load()
    except PhotoValidationError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise PhotoValidationError("Uploaded file is corrupted or not a valid image.") from exc

    return ALLOWED_IMAGE_FORMATS[img_format]


async def _read_upload_with_limit(upload_file: UploadFile, max_bytes: int) -> bytes:
    """Read an uploaded file in chunks while enforcing a strict maximum byte limit."""
    chunks: list[bytes] = []
    total_read = 0
    chunk_size = 64 * 1024  # 64 KB

    while True:
        chunk = await upload_file.read(chunk_size)
        if not chunk:
            break
        total_read += len(chunk)
        if total_read > max_bytes:
            raise PhotoTooLargeError("Image file exceeds the maximum allowed size of 5 MB.")
        chunks.append(chunk)

    return b"".join(chunks)


async def upload_issue_photo(
    db: Session,
    ticket_id: str,
    photo_type: str,
    upload_file: UploadFile,
    current_user: Optional[User],
) -> tuple[Photo, str]:
    """
    Validate and save an uploaded issue photo to disk and SQLite.

    - Verifies the target issue exists.
    - Enforces RBAC and database-backed ownership checks:
      * Officers and admins may upload both 'before' and 'after' photos.
      * Citizens may upload only 'before' photos to their own non-anonymous issues.
    - Enforces a 5 MB limit and validates real image bytes with Pillow.
    - Generates a server-side filename inside backend/uploads/ (never trusting client filename).
    - Rolls back the DB transaction and deletes the file from disk if saving fails.
    """
    issue = get_issue_by_ticket_id(db=db, ticket_id=ticket_id)
    if issue is None:
        raise IssueNotFoundError(f"Issue with ticket ID '{ticket_id}' was not found.")

    if current_user is None:
        if photo_type != "before" or not issue.is_anonymous or issue.reporter_id is not None:
            raise PhotoPermissionError(
                "Only before photos on anonymous public reports may be uploaded without an account."
            )
    elif current_user.role == "citizen":
        if photo_type != "before":
            raise PhotoPermissionError("Citizens are only permitted to upload 'before' photos.")
        if issue.is_anonymous or issue.reporter_id != current_user.id:
            raise PhotoPermissionError("You do not have permission to upload photos to this issue.")
    elif current_user.role not in ("officer", "admin"):
        raise PhotoPermissionError("You do not have permission to upload photos.")

    raw_bytes = await _read_upload_with_limit(upload_file, MAX_PHOTO_SIZE_BYTES)
    ext = _validate_image_bytes(raw_bytes)

    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    safe_filename = f"{issue.ticket_id}_{photo_type}_{uuid4().hex}{ext}"
    target_path = (UPLOADS_DIR / safe_filename).resolve()

    # Defense-in-depth check ensuring the resolved path stays inside UPLOADS_DIR
    if target_path.parent != UPLOADS_DIR:
        raise ValueError("Resolved upload path escapes the uploads directory.")

    relative_path = f"uploads/{safe_filename}"
    file_written = False

    try:
        target_path.write_bytes(raw_bytes)
        file_written = True

        photo = Photo(
            issue_id=issue.id,
            photo_type=photo_type,
            file_path=relative_path,
        )
        db.add(photo)
        create_issue_audit_log(
            db=db,
            issue_id=issue.id,
            user_id=current_user.id if current_user else None,
            action="photo_uploaded",
            details=f"{photo_type} evidence photo uploaded.",
        )
        db.commit()
        db.refresh(photo)
        return photo, issue.ticket_id
    except SQLAlchemyError:
        db.rollback()
        if file_written:
            target_path.unlink(missing_ok=True)
        raise
    except Exception:
        db.rollback()
        if file_written:
            target_path.unlink(missing_ok=True)
        raise
