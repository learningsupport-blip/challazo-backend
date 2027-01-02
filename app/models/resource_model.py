"""
Resources: short hackathon-skill videos students watch from the sidebar.

Super Admin keeps them in the ``resources`` collection. A student's progress on
one video is in ``resource_progress`` under ``<user_id>_<resource_id>``.
"""

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

from app.models.string_utils import strip_optional, strip_required
from app.utils.time import ISTDateTime


# Topic key -> display name. The order here is the order the picker shows.
RESOURCE_TOPICS: dict[str, str] = {
    "hackathon_fundamentals": "Hackathon Fundamentals",
    "problem_discovery": "Problem Discovery",
    "problem_validation": "Problem Validation",
    "solution_ideation": "Solution Ideation",
    "product_planning": "Product Planning",
    "product_development": "Product Development",
    "testing_refinement": "Testing & Refinement",
    "pitching_storytelling": "Pitching & Storytelling",
    "documentation_submission": "Documentation & Submission",
}

ProgressStatus = Literal["not_started", "opened", "completed"]


def _check_topic(value: str) -> str:
    key = str(value or "").strip()
    if key not in RESOURCE_TOPICS:
        raise ValueError(f"topic must be one of: {', '.join(RESOURCE_TOPICS)}")
    return key


class ResourceCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=150)
    description: Optional[str] = Field(None, max_length=1000)
    video_url: str = Field(..., min_length=1, max_length=500)
    topic: str
    is_hidden: bool = False

    @field_validator("title", "video_url", mode="before")
    @classmethod
    def normalize_required(cls, value: str) -> str:
        return strip_required(value)

    @field_validator("description", mode="before")
    @classmethod
    def normalize_description(cls, value: Optional[str]) -> Optional[str]:
        return strip_optional(value)

    @field_validator("topic")
    @classmethod
    def known_topic(cls, value: str) -> str:
        return _check_topic(value)


class ResourceUpdateRequest(BaseModel):
    """Only the fields sent are changed. Send is_hidden alone to hide or show."""

    title: Optional[str] = Field(None, min_length=1, max_length=150)
    description: Optional[str] = Field(None, max_length=1000)
    video_url: Optional[str] = Field(None, min_length=1, max_length=500)
    topic: Optional[str] = None
    is_hidden: Optional[bool] = None

    @field_validator("title", "video_url", mode="before")
    @classmethod
    def normalize_required(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return strip_required(value)

    @field_validator("description", mode="before")
    @classmethod
    def normalize_description(cls, value: Optional[str]) -> Optional[str]:
        return strip_optional(value)

    @field_validator("topic")
    @classmethod
    def known_topic(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return _check_topic(value)


class ResourceOrderRequest(BaseModel):
    ids: list[str] = Field(..., min_length=1)


class ResourceProgressRequest(BaseModel):
    status: Literal["opened", "completed"]


class ResourceResponse(BaseModel):
    id: str
    title: str
    description: Optional[str] = None
    video_url: str
    video_provider: Literal["youtube", "drive"]
    video_id: str
    topic: str
    is_hidden: bool = False
    order: int
    created_by: str
    updated_by: Optional[str] = None
    created_at: ISTDateTime
    updated_at: ISTDateTime


class StudentResourceResponse(BaseModel):
    id: str
    title: str
    description: Optional[str] = None
    video_url: str
    video_provider: Literal["youtube", "drive"]
    video_id: str
    topic: str
    order: int
    status: ProgressStatus
    opened_at: Optional[ISTDateTime] = None
    completed_at: Optional[ISTDateTime] = None


class ResourceProgressResponse(BaseModel):
    resource_id: str
    status: ProgressStatus
    opened_at: Optional[ISTDateTime] = None
    completed_at: Optional[ISTDateTime] = None


class ResourceProgressSummary(BaseModel):
    resource_id: str
    title: str
    topic: str
    is_hidden: bool = False
    opened_count: int
    completed_count: int


class ResourceTopicOption(BaseModel):
    key: str
    name: str
