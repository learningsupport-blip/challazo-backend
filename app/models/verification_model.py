"""Request/response schemas for verified student and evaluator registration."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

from app.exceptions import BadRequestError
from app.models.string_utils import strip_required
from app.models.user_model import NXTWAVE_EMAIL_DOMAIN
from app.utils.phone import normalize_e164

RegistrationRole = Literal["student", "evaluator"]

_PASSWORD_LETTER = re.compile(r"[A-Za-z]")
_PASSWORD_DIGIT = re.compile(r"\d")
_OTP_DIGITS = re.compile(r"^\d{6}$")


def validate_password_strength(password: str) -> str:
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters")
    if not _PASSWORD_LETTER.search(password) or not _PASSWORD_DIGIT.search(password):
        raise ValueError("Password must contain at least 1 letter and 1 number")
    return password


def require_strong_password(password: str) -> None:
    """
    400 WEAK_PASSWORD with the rule it breaks. The auth service has the same
    rule, so check before Firebase or the auth service is touched.
    """
    try:
        validate_password_strength(password)
    except ValueError as exc:
        raise BadRequestError(str(exc), code="WEAK_PASSWORD") from exc


def validate_nxtwave_email(email: str) -> str:
    normalized = email.lower()
    if not normalized.endswith(NXTWAVE_EMAIL_DOMAIN):
        raise ValueError(f"Evaluator email must be a Nxtwave address ({NXTWAVE_EMAIL_DOMAIN})")
    return normalized


class RegisterStartRequest(BaseModel):
    session_id: str | None = Field(None, min_length=8, max_length=80)
    email: EmailStr | None = None
    mobile_number: str | None = Field(None, min_length=8, max_length=20)
    role: RegistrationRole = "student"

    @field_validator("session_id", mode="before")
    @classmethod
    def normalize_session_id(cls, value: str | None) -> str | None:
        if value is None or not str(value).strip():
            return None
        return strip_required(value)

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value: str | None) -> str | None:
        if value is None or not str(value).strip():
            return None
        return strip_required(value).lower()

    @field_validator("mobile_number", mode="before")
    @classmethod
    def normalize_mobile(cls, value: str | None) -> str | None:
        if value is None or not str(value).strip():
            return None
        return normalize_e164(str(value).strip())

    @model_validator(mode="after")
    def require_identifier(self) -> "RegisterStartRequest":
        if not self.email and not self.mobile_number:
            raise ValueError("At least one of email or mobile_number is required")
        if self.role == "evaluator" and self.email:
            validate_nxtwave_email(str(self.email))
        return self


class RegisterStartResponse(BaseModel):
    session_id: str


class AccountVerificationStartResponse(BaseModel):
    """OTP session for a signed-in student or evaluator asked to verify."""

    session_id: str
    email: str
    mobile_number: str = ""
    email_required: bool = False
    mobile_required: bool = False


class AccountVerificationCompleteRequest(BaseModel):
    session_id: str = Field(..., min_length=8, max_length=80)


class EmailSendOtpRequest(BaseModel):
    session_id: str = Field(..., min_length=8, max_length=80)
    email: EmailStr

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return strip_required(value).lower()

    @field_validator("session_id", mode="before")
    @classmethod
    def normalize_session(cls, value: str) -> str:
        return strip_required(value)


class EmailVerifyOtpRequest(BaseModel):
    session_id: str = Field(..., min_length=8, max_length=80)
    code: str = Field(..., min_length=6, max_length=6)

    @field_validator("session_id", "code", mode="before")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return strip_required(value)

    @field_validator("code")
    @classmethod
    def six_digits(cls, value: str) -> str:
        if not _OTP_DIGITS.match(value):
            raise ValueError("Code must be 6 digits")
        return value


class VerifyPhoneTokenRequest(BaseModel):
    session_id: str = Field(..., min_length=8, max_length=80)
    firebase_id_token: str = Field(..., min_length=20)
    mobile_number: str = Field(..., min_length=8, max_length=20)

    @field_validator("session_id", "firebase_id_token", mode="before")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return strip_required(value)

    @field_validator("mobile_number")
    @classmethod
    def normalize_mobile(cls, value: str) -> str:
        return normalize_e164(value)


class RegisterCompleteRequest(BaseModel):
    """
    Student sign-up. Two body shapes are accepted:

    - **V2 (short form):** send ``is_nxtwave_student``. ``product_id`` is
      required when it is true. No mobile, campus, batch, NIAT ID, or college
      ID: the student adds those on first login
      (``POST /auth/student-profile/complete``).
    - **V1 (legacy):** omit ``is_nxtwave_student`` and send ``university_id``,
      ``batch_id``, ``mobile_number``, and ``niat_id`` or ``college_id``.
    """

    session_id: str = Field(..., min_length=8, max_length=80)
    first_name: str = Field(..., min_length=1, max_length=50)
    last_name: str = Field(..., min_length=1, max_length=50)
    email: EmailStr
    is_nxtwave_student: bool | None = Field(
        None,
        description="V2. Answer to 'Are you a NxtWave student?'. Its presence selects V2.",
    )
    product_id: str | None = Field(
        None,
        max_length=64,
        description=(
            "V2. Id from GET /products. Required when is_nxtwave_student is true; "
            "ignored when false (the General product is used)."
        ),
    )
    university_id: str | None = Field(
        None,
        min_length=1,
        max_length=64,
        description="V1 only. Id from GET /universities (admin-created catalogue)",
    )
    university_name: str | None = Field(
        None,
        min_length=1,
        max_length=200,
        description="Ignored; name is taken from the selected university",
    )
    batch_id: str | None = Field(
        None,
        min_length=1,
        max_length=64,
        description="V1 only. Id from GET /universities/{university_id}/batches",
    )
    niat_id: str | None = Field(
        None,
        min_length=1,
        description=(
            "Required when the selected university college_type is NIAT. "
            "Any length is accepted."
        ),
    )
    college_id: str | None = Field(
        None,
        min_length=1,
        max_length=50,
        description='Required when the selected university college_type is "Non NIAT".',
    )
    mobile_number: str | None = Field(None, min_length=8, max_length=20)
    password: str = Field(..., min_length=8, max_length=128)
    confirm_password: str | None = Field(None, min_length=8, max_length=128)

    @field_validator("session_id", "first_name", "last_name", mode="before")
    @classmethod
    def normalize_required_text(cls, value: str) -> str:
        return strip_required(value)

    @field_validator(
        "niat_id", "college_id", "university_id", "batch_id", "product_id", mode="before"
    )
    @classmethod
    def normalize_optional_text(cls, value: str | None) -> str | None:
        if value is None or not str(value).strip():
            return None
        return strip_required(value)

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return strip_required(value).lower()

    @field_validator("mobile_number", mode="before")
    @classmethod
    def normalize_mobile(cls, value: str | None) -> str | None:
        if value is None or not str(value).strip():
            return None
        return normalize_e164(str(value))

    @field_validator("password")
    @classmethod
    def password_rules(cls, value: str) -> str:
        return validate_password_strength(value)

    @property
    def is_v2(self) -> bool:
        """
        V2 sign-up is chosen by sending ``is_nxtwave_student``.

        V1 support (campus, batch, IDs, and mobile at sign-up) can be removed
        once the old frontend is retired: drop this property, the V1 fields,
        and ``VerificationService._complete_v1``.
        """
        return self.is_nxtwave_student is not None

    @model_validator(mode="after")
    def check_shape(self) -> "RegisterCompleteRequest":
        if self.confirm_password is not None and self.password != self.confirm_password:
            raise ValueError("Password and confirm password do not match")
        if self.is_v2:
            if self.confirm_password is None:
                raise ValueError("confirm_password is required")
            v1_fields = ("university_id", "batch_id", "niat_id", "college_id", "mobile_number")
            sent = [name for name in v1_fields if getattr(self, name) is not None]
            if sent:
                raise ValueError(
                    "These fields are not part of the short sign-up form; send them "
                    f"on profile completion instead: {', '.join(sent)}"
                )
            return self
        # V1 (legacy) body: the fields the old form always sent.
        missing = [
            name
            for name in ("university_id", "batch_id", "mobile_number")
            if getattr(self, name) is None
        ]
        if missing:
            raise ValueError(f"Field required: {', '.join(missing)}")
        return self


class EvaluatorRegisterCompleteRequest(BaseModel):
    session_id: str = Field(..., min_length=8, max_length=80)
    first_name: str = Field(..., min_length=1, max_length=50)
    last_name: str = Field(..., min_length=1, max_length=50)
    employee_id: str = Field(..., min_length=1, max_length=50)
    email: EmailStr
    mobile_number: str = Field(..., min_length=8, max_length=20)
    password: str = Field(..., min_length=8, max_length=128)
    confirm_password: str | None = Field(None, min_length=8, max_length=128)

    @field_validator("session_id", "first_name", "last_name", "employee_id", mode="before")
    @classmethod
    def normalize_required_text(cls, value: str) -> str:
        return strip_required(value)

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return validate_nxtwave_email(strip_required(value))

    @field_validator("mobile_number")
    @classmethod
    def normalize_mobile(cls, value: str) -> str:
        return normalize_e164(value)

    @field_validator("password")
    @classmethod
    def password_rules(cls, value: str) -> str:
        return validate_password_strength(value)

    @model_validator(mode="after")
    def passwords_match(self) -> "EvaluatorRegisterCompleteRequest":
        if self.confirm_password is not None and self.password != self.confirm_password:
            raise ValueError("Password and confirm password do not match")
        return self


class ForgotPasswordStartRequest(BaseModel):
    """Start a password-reset session. Email must already be registered."""

    email: EmailStr

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return strip_required(value).lower()


class ForgotPasswordStartResponse(BaseModel):
    session_id: str
    message: str
    mobile_last4: str
    mobile_number: str = Field(
        ...,
        description=(
            "Registered E.164 mobile for Firebase Phone Auth. " "Show only mobile_last4 in the UI."
        ),
    )


class ForgotPasswordResetRequest(BaseModel):
    """Set a new password after email OTP and phone verification succeed."""

    session_id: str = Field(..., min_length=8, max_length=80)
    email: EmailStr
    mobile_number: str = Field(..., min_length=8, max_length=20)
    # The strength rule is checked by the service: 400 WEAK_PASSWORD.
    new_password: str = Field(..., min_length=1, max_length=128)
    confirm_password: str | None = Field(None, min_length=1, max_length=128)

    @field_validator("session_id", mode="before")
    @classmethod
    def normalize_session(cls, value: str) -> str:
        return strip_required(value)

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return strip_required(value).lower()

    @field_validator("mobile_number")
    @classmethod
    def normalize_mobile(cls, value: str) -> str:
        return normalize_e164(value)

    @model_validator(mode="after")
    def passwords_match(self) -> "ForgotPasswordResetRequest":
        if self.confirm_password is not None and self.new_password != self.confirm_password:
            raise ValueError("Password and confirm password do not match")
        return self


class ForgotPasswordResetResponse(BaseModel):
    message: str
    email: str


class StaffProfileStartRequest(BaseModel):
    """First login: verify the account email and a new mobile number."""

    email: EmailStr
    mobile_number: str = Field(..., min_length=8, max_length=20)

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return strip_required(value).lower()

    @field_validator("mobile_number")
    @classmethod
    def normalize_mobile(cls, value: str) -> str:
        return normalize_e164(value)


class StaffProfileStartResponse(BaseModel):
    session_id: str


class StaffProfileCompleteRequest(BaseModel):
    """Save employee ID after the same email OTP and phone checks succeed."""

    session_id: str = Field(..., min_length=8, max_length=80)
    email: EmailStr
    mobile_number: str = Field(..., min_length=8, max_length=20)
    employee_id: str = Field(..., min_length=1, max_length=50)

    @field_validator("session_id", "employee_id", mode="before")
    @classmethod
    def normalize_required_text(cls, value: str) -> str:
        return strip_required(value)

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return strip_required(value).lower()

    @field_validator("mobile_number")
    @classmethod
    def normalize_mobile(cls, value: str) -> str:
        return normalize_e164(value)


class StaffProfileCompleteResponse(BaseModel):
    message: str
    profile_completed: bool = True
    email: str
    mobile_no: str
    employee_id: str
    email_verified: bool = True
    phone_verified: bool = True


class StudentProfileStartRequest(BaseModel):
    """First login after the short sign-up: the portal linked mobile number."""

    mobile_number: str = Field(
        ...,
        min_length=8,
        max_length=20,
        description="Portal linked mobile number. Verified with Firebase Phone Auth for now.",
    )

    @field_validator("mobile_number")
    @classmethod
    def normalize_mobile(cls, value: str) -> str:
        return normalize_e164(value)


class StudentProfileStartResponse(BaseModel):
    session_id: str
    mobile_number: str = Field(..., description="E.164 number to pass to Firebase Phone Auth.")
    mobile_verification_required: bool = Field(
        True,
        description=(
            "False when Super Admin turned student mobile OTP off. Then skip "
            "POST /auth/verify-phone-token and call complete directly."
        ),
    )
    product_category: str | None = Field(
        None,
        description="NIAT also needs university_id (campus), batch_id, and niat_id on complete.",
    )


class StudentProfileCompleteRequest(BaseModel):
    """
    Finish the student profile.

    Every product needs the verified ``mobile_number``. A NIAT product also
    needs ``university_id`` (campus), ``batch_id`` and ``niat_id``; the other
    products ignore those three fields.
    """

    session_id: str = Field(..., min_length=8, max_length=80)
    mobile_number: str = Field(..., min_length=8, max_length=20)
    university_id: str | None = Field(
        None, max_length=64, description="NIAT only. Campus id from GET /universities."
    )
    batch_id: str | None = Field(
        None,
        max_length=64,
        description="NIAT only. Id from GET /universities/{university_id}/batches.",
    )
    niat_id: str | None = Field(None, description="NIAT only. Must be unique.")

    @field_validator("session_id", mode="before")
    @classmethod
    def normalize_session(cls, value: str) -> str:
        return strip_required(value)

    @field_validator("university_id", "batch_id", "niat_id", mode="before")
    @classmethod
    def normalize_optional_text(cls, value: str | None) -> str | None:
        if value is None or not str(value).strip():
            return None
        return strip_required(value)

    @field_validator("mobile_number")
    @classmethod
    def normalize_mobile(cls, value: str) -> str:
        return normalize_e164(value)


class VerificationOkResponse(BaseModel):
    email_verified: bool = False
    phone_verified: bool = False
    message: str
