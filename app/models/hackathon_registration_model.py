"""Hackathon registration settings, student registrations, and the admin list."""

from typing import Optional

from pydantic import BaseModel, Field, field_validator

from app.utils.time import ISTDateTime


def _dedupe(value: list[str]) -> list[str]:
    out: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return out


class RegistrationSettingsUpdateRequest(BaseModel):
    """
    Who must register, and who may.

    ``all_products`` / ``product_ids`` are optional and write the same
    ``visibility`` fields as PUT /hackathons/{id}/visibility. Omit them to keep
    the current products.
    """

    registration_required: bool
    eligible_university_ids: list[str] = Field(
        default_factory=list,
        description="NIAT campuses. Empty means every campus.",
    )
    eligible_batch_ids: list[str] = Field(
        default_factory=list,
        description="Batches of the selected campuses. Empty means every batch.",
    )
    all_products: Optional[bool] = None
    product_ids: Optional[list[str]] = None
    max_registrations: Optional[int] = Field(
        default=None,
        ge=1,
        description="Most students who can register. null removes the limit; omit to keep it.",
    )

    @field_validator("eligible_university_ids", "eligible_batch_ids")
    @classmethod
    def dedupe(cls, value: list[str]) -> list[str]:
        return _dedupe(value)

    @field_validator("product_ids")
    @classmethod
    def dedupe_products(cls, value: Optional[list[str]]) -> Optional[list[str]]:
        return None if value is None else _dedupe(value)


class RegistrationProductOption(BaseModel):
    id: str
    name: str
    category: str
    is_active: bool = True


class RegistrationBatchOption(BaseModel):
    id: str
    name: str


class RegistrationUniversityOption(BaseModel):
    id: str
    name: str
    location: str = ""
    display_label: str = ""
    batches: list[RegistrationBatchOption] = Field(default_factory=list)


class RegistrationSettingsResponse(BaseModel):
    hackathon_id: str
    registration_required: bool
    eligible_university_ids: list[str] = Field(default_factory=list)
    eligible_batch_ids: list[str] = Field(default_factory=list)
    max_registrations: Optional[int] = None
    registered_count: int = 0
    all_products: bool = True
    product_ids: list[str] = Field(default_factory=list)
    products: list[RegistrationProductOption] = Field(default_factory=list)
    universities: list[RegistrationUniversityOption] = Field(
        default_factory=list,
        description="NIAT campuses only, each with its batches.",
    )


class HackathonRegistrationResponse(BaseModel):
    id: str
    hackathon_id: str
    user_id: str
    name: str = ""
    email: str = ""
    product_id: Optional[str] = None
    product_name: Optional[str] = None
    product_category: Optional[str] = None
    university_id: Optional[str] = None
    university: Optional[str] = None
    batch_id: Optional[str] = None
    batch_name: Optional[str] = None
    registered_at: ISTDateTime


class HackathonRegistrationListItem(HackathonRegistrationResponse):
    """Admin list row. ``can_remove`` is the same rule the remove endpoint applies."""

    has_team: bool = False
    has_enrollment: bool = False
    has_submission: bool = False
    can_remove: bool = True


class HackathonRegistrationPage(BaseModel):
    items: list[HackathonRegistrationListItem]
    total: int = Field(..., ge=0)
    page: int = Field(..., ge=1)
    page_size: int = Field(..., ge=1, le=100)
    registered_count: int = Field(0, description="All registrations, not only this filter.")
    max_registrations: Optional[int] = None
