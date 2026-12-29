"""
User data models and schemas
"""

from typing import Literal, Optional

from app.utils.time import OptionalISTDateTime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.models.product_model import ProductCategory
from app.models.string_utils import strip_optional, strip_required


UserRole = Literal["super_admin", "admin", "evaluator", "student", "custom"]
ApprovalStatus = Literal["pending", "approved"]

USER_ROLES: tuple[UserRole, ...] = ("super_admin", "admin", "evaluator", "student", "custom")
NXTWAVE_EMAIL_DOMAIN = "@nxtwave.co.in"


class VerificationDue(BaseModel):
    """What a signed-in account must still verify: the email only."""

    email: bool = False


class TeamMember(BaseModel):
    """A non-leader member on a student hackathon team."""

    name: str = Field(..., min_length=1, max_length=100)
    email: EmailStr

    @field_validator("name", mode="before")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        return strip_required(value)


class ProfileUpdateRequest(BaseModel):
    """Signed-in user editing their own profile. Email and mobile stay unchanged."""

    first_name: str = Field(..., min_length=1, max_length=50)
    last_name: str = Field(..., min_length=1, max_length=50)
    employee_id: Optional[str] = Field(None, max_length=50)

    @field_validator("first_name", "last_name", mode="before")
    @classmethod
    def normalize_name_parts(cls, value: str) -> str:
        return strip_required(value)

    @field_validator("employee_id", mode="before")
    @classmethod
    def normalize_employee_id(cls, value: str | None) -> str | None:
        return strip_optional(value)


class UserUpdate(BaseModel):
    """Schema for user updates"""

    name: Optional[str] = Field(None, min_length=1, max_length=100)

    @field_validator("name", mode="before")
    @classmethod
    def normalize_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return strip_required(value)


class UserResponse(BaseModel):
    """Schema for user response"""

    model_config = ConfigDict(from_attributes=True)

    id: str
    first_name: str = ""
    last_name: str = ""
    name: str
    email: str
    role: UserRole
    niat_id: Optional[str] = None
    college_id: Optional[str] = None
    college_type: Optional[Literal["NIAT", "Non NIAT"]] = None
    employee_id: Optional[str] = None
    mobile_no: Optional[str] = None
    team_name: Optional[str] = None
    university: Optional[str] = None
    university_id: Optional[str] = None
    university_location: Optional[str] = None
    batch_id: Optional[str] = None
    batch_name: Optional[str] = None
    product_id: Optional[str] = Field(
        None, description="Product from GET /products. Empty for staff and older students."
    )
    product_name: Optional[str] = None
    product_category: Optional[ProductCategory] = None
    is_nxtwave_student: Optional[bool] = Field(
        None, description="Answer to 'Are you a NxtWave student?' at sign-up."
    )
    team_leader_name: Optional[str] = None
    team_members: Optional[list[TeamMember]] = None
    approval_status: Optional[ApprovalStatus] = None
    custom_role_id: Optional[str] = None
    custom_role_name: Optional[str] = None
    permissions: list[str] = Field(
        default_factory=list,
        description="Application areas this user may open. Empty for students and evaluators.",
    )
    profile_completed: bool = Field(
        True,
        description=(
            "False until the first-login profile is saved: a Super Admin-created "
            "admin or custom user (POST /auth/profile/complete), or a student who "
            "signed up with the short form (POST /auth-v2/student-profile/complete)."
        ),
    )
    email_verified: Optional[bool] = None
    phone_verified: Optional[bool] = None
    verification_due: VerificationDue = Field(
        default_factory=VerificationDue,
        description=(
            "True for a channel only after Super Admin has released verification "
            "for this account and that channel is still unverified."
        ),
    )
    created_at: OptionalISTDateTime = None
    updated_at: OptionalISTDateTime = None


class OverviewPendingEvaluator(BaseModel):
    """One pending evaluator shown on the Overview panel."""

    id: str
    name: str = ""
    email: str = ""


class AdminOverviewResponse(BaseModel):
    """Counts for Overview. The hackathon list stays on GET /hackathons."""

    total_users: int = 0
    student_count: int = 0
    evaluator_count: int = 0
    pending_count: int = 0
    pending_evaluators: list[OverviewPendingEvaluator] = Field(default_factory=list)


class PaginatedUsersResponse(BaseModel):
    """One page of Student Management (or another role filter on GET /admin/users)."""

    items: list[UserResponse]
    total: int = Field(
        ...,
        ge=0,
        description="How many users match the role, college, and search, across every page.",
    )
    page: int = Field(..., ge=1)
    page_size: int = Field(..., ge=1, le=100)


class CsrfTokenResponse(BaseModel):
    """CSRF token for cookie-authenticated cross-origin clients."""

    csrf_token: str


class CurrentUser(BaseModel):
    """Schema for current authenticated user"""

    user_id: str
    email: str
    role: UserRole
    name: str
    university_id: Optional[str] = None
    batch_id: Optional[str] = None
    product_id: Optional[str] = None
    product_category: Optional[str] = None
    approval_status: Optional[ApprovalStatus] = None
    custom_role_id: Optional[str] = None
    permissions: list[str] = Field(default_factory=list)
    profile_completed: bool = True
