"""Schemas for email codes, the staff first-login profile and account verification."""

from __future__ import annotations

import re
from pydantic import BaseModel, EmailStr, Field, field_validator

from app.exceptions import BadRequestError
from app.models.string_utils import strip_required
from app.models.user_model import NXTWAVE_EMAIL_DOMAIN
from app.utils.phone import normalize_e164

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


class AccountVerificationStartResponse(BaseModel):
    """Email code session for a signed-in account asked to verify."""

    session_id: str
    email: str
    email_required: bool = False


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


class StaffProfileStartRequest(BaseModel):
    """First login: verify the account email (email code only)."""

    email: EmailStr

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return strip_required(value).lower()


class StaffProfileStartResponse(BaseModel):
    session_id: str


class StaffProfileCompleteRequest(BaseModel):
    """Save employee ID and mobile (a plain field) after the email code is verified."""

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


class VerificationOkResponse(BaseModel):
    email_verified: bool = False
    phone_verified: bool = False
    message: str
