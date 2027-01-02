"""
Resources: short hackathon-skill videos students watch from the sidebar.

Super Admin uploads each video to the evaluation bucket under ``resources/`` and
keeps the details in the ``resources`` collection. A student's progress on one
video is in ``resource_progress`` under ``<user_id>_<resource_id>``.
"""

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

from app.models.string_utils import strip_optional, strip_required
from app.utils.time import ISTDateTime


OTHER_TOPIC = "other"

# Topic key -> display name. The order here is the order the picker shows.
# "other" needs a custom_topic; the fixed topics must not have one.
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
    OTHER_TOPIC: "Other",
}

ProgressStatus = Literal["not_started", "opened", "completed"]


def _check_topic(value: str) -> str:
    key = str(value or "").strip()
    if key not in RESOURCE_TOPICS:
        raise ValueError(f"topic must be one of: {', '.join(RESOURCE_TOPICS)}")
    return key


class ResourceUploadRequest(BaseModel):
    filename: str = Field(..., min_length=1, max_length=255)
    content_type: Optional[str] = Field(None, max_length=200)
    size: int

    @field_validator("filename", mode="before")
    @classmethod
    def normalize_filename(cls, value: str) -> str:
        return strip_required(value)

    @field_validator("content_type", mode="before")
    @classmethod
    def normalize_content_type(cls, value: Optional[str]) -> Optional[str]:
        return strip_optional(value)


class ResourceUploadResponse(BaseModel):
    """PUT the file to ``upload_url`` with ``required_headers``, then save ``video_path``."""

    upload_url: str
    video_path: str
    object_name: str
    content_type: str
    required_headers: dict[str, str]
    expires_in_seconds: int
    max_upload_bytes: int


class ResourceCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=150)
    description: Optional[str] = Field(None, max_length=1000)
    video_path: str = Field(..., min_length=1, max_length=500)
    topic: str
    custom_topic: Optional[str] = Field(None, max_length=60)
    is_hidden: bool = False

    @field_validator("title", "video_path", mode="before")
    @classmethod
    def normalize_required(cls, value: str) -> str:
        return strip_required(value)

    @field_validator("description", "custom_topic", mode="before")
    @classmethod
    def normalize_optional(cls, value: Optional[str]) -> Optional[str]:
        return strip_optional(value)

    @field_validator("topic")
    @classmethod
    def known_topic(cls, value: str) -> str:
        return _check_topic(value)


class ResourceUpdateRequest(BaseModel):
    """Only the fields sent are changed. Send is_hidden alone to hide or show."""

    title: Optional[str] = Field(None, min_length=1, max_length=150)
    description: Optional[str] = Field(None, max_length=1000)
    video_path: Optional[str] = Field(None, min_length=1, max_length=500)
    topic: Optional[str] = None
    custom_topic: Optional[str] = Field(None, max_length=60)
    is_hidden: Optional[bool] = None

    @field_validator("title", "video_path", mode="before")
    @classmethod
    def normalize_required(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return strip_required(value)

    @field_validator("description", "custom_topic", mode="before")
    @classmethod
    def normalize_optional(cls, value: Optional[str]) -> Optional[str]:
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
    video_path: str
    video_play_url: Optional[str] = None
    topic: str
    custom_topic: Optional[str] = None
    is_hidden: bool = False
    order: int
    created_by: str
    updated_by: Optional[str] = None
    created_at: ISTDateTime
    updated_at: ISTDateTime


class StudentResourceResponse(BaseModel):
    """No bucket path here: students only get the short-lived play link."""

    id: str
    title: str
    description: Optional[str] = None
    video_play_url: Optional[str] = None
    topic: str
    custom_topic: Optional[str] = None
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
    custom_topic: Optional[str] = None
    is_hidden: bool = False
    opened_count: int
    completed_count: int


class ResourceTopicOption(BaseModel):
    key: str
    name: str
