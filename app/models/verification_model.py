"""Password rules shared with the auth service."""

from __future__ import annotations

import re

from app.exceptions import BadRequestError

_PASSWORD_LETTER = re.compile(r"[A-Za-z]")
_PASSWORD_DIGIT = re.compile(r"\d")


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
