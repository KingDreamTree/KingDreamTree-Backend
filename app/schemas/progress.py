"""Read-only monthly history. Scores and recommendations are existing analysis output."""

from datetime import date, datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.schemas.analysis import AnalysisResponse


class ProgressPhoto(BaseModel):
    photo_id: UUID
    signed_url: str | None = None
    signed_url_expires_at: datetime | None = None


class ProgressRecord(BaseModel):
    record_id: UUID
    target_session_id: UUID
    analysis_session_id: UUID
    measured_at: date
    similarity_score: int | None = Field(default=None, ge=0, le=100)
    score_source: str
    summary: str | None = None
    is_demo: bool
    user_photo: ProgressPhoto | None = None


class ProgressHistory(BaseModel):
    target_session_id: UUID | None = None
    items: list[ProgressRecord] = Field(default_factory=list)


class ProgressDetail(ProgressRecord):
    reference_photo: ProgressPhoto | None = None
    analysis: AnalysisResponse
