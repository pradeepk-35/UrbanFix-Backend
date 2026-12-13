"""
Pydantic schemas and validators for issue photo uploads.
"""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict


def _normalize_photo_type(value: object) -> object:
    if isinstance(value, str):
        return value.strip().lower()
    return value


PhotoType = Annotated[
    Literal["before", "after"],
    BeforeValidator(_normalize_photo_type),
]


class PhotoResponse(BaseModel):
    """Response schema returned after storing an uploaded issue photo."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    issue_id: int
    ticket_id: str
    photo_type: str
    filename: str
    file_path: str
    uploaded_at: datetime
