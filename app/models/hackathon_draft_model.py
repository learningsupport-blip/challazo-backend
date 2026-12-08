"""Schemas for admin hackathon creation drafts (save-and-continue wizard)."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from app.models.hackathon_model import _normalize_optional_url
from app.models.string_utils import strip_optional
from app.utils.hackathon_schedule import (
    DEFAULT_END_TIME,
    DEFAULT_START_TIME,
    assert_window_order,
    normalize_clock,
)
from app.utils.time import ISTDateTime

DraftStep = Literal[
    "basics", "guidelines", "themes", "timeline", "prizes", "banner", "who_can_join", "review"
]

DRAFT_STEPS: tuple[DraftStep, ...] = (
    "basics",
    "guidelines",
    "themes",
    "timeline",
    "prizes",
    "banner",
    "who_can_join",
    "review",
)


def _dedupe(value: Optional[list[str]]) -> Optional[list[str]]:
    if value is None:
        return None
    out: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return out


class HackathonDraftUpdateRequest(BaseModel):
    """Partial wizard payload — all fields optional for section saves."""

    current_step: Optional[DraftStep] = None
    completed_steps: Optional[list[DraftStep]] = None
    name: Optional[str] = Field(None, max_length=200)
    description: Optional[str] = Field(None, max_length=10000)
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    guidelines: Optional[str] = Field(None, max_length=10000)
    evaluator_guidelines: Optional[str] = Field(None, max_length=10000)
    hackathon_url: Optional[str] = Field(None, max_length=2000)
    documents_url: Optional[str] = Field(default=None, max_length=2000)
    theme_ids: Optional[list[str]] = None
    timeline: Optional[list[dict]] = None
    prizes: Optional[dict] = None
    # Products step: true opens it to every product, else product_ids.
    all_products: Optional[bool] = None
    product_ids: Optional[list[str]] = None
    # Who can join step: same rules as PUT /hackathons/{id}/registration-settings.
    registration_required: Optional[bool] = None
    eligible_university_ids: Optional[list[str]] = None
    eligible_batch_ids: Optional[list[str]] = None
    # Omit to keep the saved limit; null removes it.
    max_registrations: Optional[int] = Field(default=None, ge=1)

    @field_validator("eligible_university_ids", "eligible_batch_ids")
    @classmethod
    def dedupe_ids(cls, value: Optional[list[str]]) -> Optional[list[str]]:
        return _dedupe(value)

    @field_validator(
        "name",
        "description",
        "guidelines",
        "evaluator_guidelines",
        "hackathon_url",
        mode="before",
    )
    @classmethod
    def normalize_optional_text(cls, value: Optional[str]) -> Optional[str]:
        return strip_optional(value)

    @field_validator("documents_url")
    @classmethod
    def validate_documents_url(cls, value: Optional[str]) -> Optional[str]:
        return _normalize_optional_url(value, "documents_url")

    @field_validator("start_time", mode="before")
    @classmethod
    def validate_start_time(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return normalize_clock(value, default=DEFAULT_START_TIME)

    @field_validator("end_time", mode="before")
    @classmethod
    def validate_end_time(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return normalize_clock(value, default=DEFAULT_END_TIME)

    @model_validator(mode="after")
    def validate_window(self) -> "HackathonDraftUpdateRequest":
        if self.start_date and self.end_date:
            assert_window_order(self.start_date, self.end_date, self.start_time, self.end_time)
        return self


class HackathonDraftResponse(BaseModel):
    """Full draft document for admin wizard resume."""

    id: str
    status: Literal["draft"] = "draft"
    current_step: DraftStep = "basics"
    completed_steps: list[DraftStep] = Field(default_factory=list)
    name: Optional[str] = None
    description: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    guidelines: Optional[str] = None
    evaluator_guidelines: Optional[str] = None
    hackathon_url: Optional[str] = None
    documents_url: Optional[str] = None
    theme_ids: list[str] = Field(default_factory=list)
    timeline: list[dict] = Field(default_factory=list)
    prizes: Optional[dict] = None
    all_products: bool = True
    product_ids: list[str] = Field(default_factory=list)
    registration_required: bool = True
    eligible_university_ids: list[str] = Field(default_factory=list)
    eligible_batch_ids: list[str] = Field(default_factory=list)
    max_registrations: Optional[int] = None
    banner_path: Optional[str] = None
    banner_url: Optional[str] = None
    source_hackathon_id: Optional[str] = None
    source_hackathon_name: Optional[str] = None
    created_by: str
    created_at: ISTDateTime
    updated_at: ISTDateTime


class HackathonDraftSummary(BaseModel):
    """List row for admin drafts inbox."""

    id: str
    status: Literal["draft"] = "draft"
    title: str
    current_step: DraftStep
    completed_steps: list[DraftStep] = Field(default_factory=list)
    updated_at: ISTDateTime
    created_at: ISTDateTime
    created_by: str
