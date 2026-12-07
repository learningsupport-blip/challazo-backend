"""
Product schemas (stored in the ``products`` Firestore collection).

A product is the NxtWave programme a student belongs to (NIAT, NxtWave
Academy, ...). Students pick one at sign-up. Students who are not NxtWave
students are put on the single GENERAL product by the backend.
"""

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

from app.models.string_utils import strip_required
from app.utils.time import OptionalISTDateTime


ProductCategory = Literal["NIAT", "NON_NIAT", "GENERAL"]
PRODUCT_CATEGORY_NIAT: ProductCategory = "NIAT"
PRODUCT_CATEGORY_NON_NIAT: ProductCategory = "NON_NIAT"
PRODUCT_CATEGORY_GENERAL: ProductCategory = "GENERAL"
PRODUCT_CATEGORIES: tuple[str, ...] = ("NIAT", "NON_NIAT", "GENERAL")


class ProductCreateRequest(BaseModel):
    """Admin creates a product."""

    name: str = Field(..., min_length=1, max_length=100)
    category: ProductCategory
    associate_all_niat_campuses: bool = Field(
        False,
        description="Every NIAT campus belongs to this product. Allowed only for NIAT.",
    )
    # TODO(signup-v2): stored only. A later phase checks the student's mobile
    # against the NxtWave portal (OTP) when this is on.
    profile_verification_enabled: bool = Field(
        False,
        description="Stored for the future NxtWave portal check. No effect yet.",
    )
    is_active: bool = True

    @field_validator("name", mode="before")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        return strip_required(value)


class ProductUpdateRequest(BaseModel):
    """Partial update. Omitted fields keep their stored value."""

    name: Optional[str] = Field(None, min_length=1, max_length=100)
    category: Optional[ProductCategory] = None
    associate_all_niat_campuses: Optional[bool] = None
    profile_verification_enabled: Optional[bool] = None
    is_active: Optional[bool] = None

    @field_validator("name", mode="before")
    @classmethod
    def normalize_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return strip_required(value)


class ProductResponse(BaseModel):
    """A product for the admin screens."""

    id: str
    name: str
    category: ProductCategory
    associate_all_niat_campuses: bool = False
    profile_verification_enabled: bool = False
    is_active: bool = True
    created_at: OptionalISTDateTime = None
    updated_at: OptionalISTDateTime = None


class PublicProductResponse(BaseModel):
    """A product option on the sign-up page."""

    id: str
    name: str
    category: ProductCategory
