"""
Email codes for the staff first-login profile.

Sign-up, login and password reset are on challazo-auth-service. Firestore
collection ``verification_sessions`` holds short-lived state. OTP codes are
stored only as SHA-256 hashes (see ``app.utils.otp``).
"""

from __future__ import annotations

import hashlib
import logging
import os
from datetime import datetime, timedelta
from typing import Any, Callable

from app.exceptions import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    TooManyRequestsError,
)
from app.models.verification_model import (
    EmailSendOtpRequest,
    EmailVerifyOtpRequest,
    StaffProfileCompleteRequest,
    StaffProfileStartRequest,
    validate_nxtwave_email,
)
from app.services.email_service import EmailService, get_email_service
from app.services.firebase import FirebaseService
from app.services.user_service import UserService
from app.utils.ids import new_uuid
from app.utils.otp import generate_otp, hash_otp, otp_matches
from app.utils.phone import ten_digit_mobile
from app.utils.time import now_ist, parse_to_ist


logger = logging.getLogger(__name__)

SESSIONS = "verification_sessions"
RATE_LIMITS = "otp_rate_limits"
PURPOSE_STAFF_PROFILE = "staff_profile"
SESSION_TTL = timedelta(minutes=30)
OTP_TTL = timedelta(minutes=10)
RESEND_COOLDOWN = timedelta(seconds=60)
# Per-email cap (abuse). Per-IP cap is much higher so a campus NAT can register.
MAX_SENDS_PER_HOUR = 5
DEFAULT_MAX_SENDS_PER_IP_PER_HOUR = 2000
MAX_VERIFY_ATTEMPTS = 5
RATE_WINDOW = timedelta(hours=1)


def _int_env(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def email_otp_sends_per_hour() -> int:
    """Max OTP emails per address per hour (``OTP_MAX_SENDS_PER_EMAIL_PER_HOUR``)."""
    return max(0, _int_env("OTP_MAX_SENDS_PER_EMAIL_PER_HOUR", MAX_SENDS_PER_HOUR))


def ip_otp_sends_per_hour() -> int:
    """
    Max OTP emails per client IP per hour (``OTP_MAX_SENDS_PER_IP_PER_HOUR``).

    Default is high so shared campus/office NAT is not treated as one user.
    Set to ``0`` to disable the IP cap.
    """
    return max(0, _int_env("OTP_MAX_SENDS_PER_IP_PER_HOUR", DEFAULT_MAX_SENDS_PER_IP_PER_HOUR))


class VerificationService:
    def __init__(
        self,
        firebase: FirebaseService | None = None,
        user_service: UserService | None = None,
        email_service: EmailService | None = None,
        now_fn: Callable[[], datetime] | None = None,
        generate_otp_fn: Callable[[], str] | None = None,
    ):
        self.firebase = firebase or FirebaseService()
        self.user_service = user_service or UserService(firebase=self.firebase)
        self.email_service = email_service or get_email_service(firebase=self.firebase)
        self._now = now_fn or now_ist
        self._generate_otp = generate_otp_fn or generate_otp

    def _new_session_doc(
        self,
        email: str | None,
        phone: str | None,
        now: datetime,
        *,
        role: str = "student",
        purpose: str,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        return {
            "purpose": purpose,
            "role": role,
            "user_id": user_id,
            "email": email or "",
            "email_code_hash": None,
            "email_code_expires_at": None,
            "email_attempts": 0,
            "email_verified": False,
            "email_last_sent_at": None,
            "phone": phone or "",
            "phone_verified": False,
            "phone_last_sent_at": None,
            "created_at": now.isoformat(),
            "expires_at": (now + SESSION_TTL).isoformat(),
        }

    def send_email_otp(self, request: EmailSendOtpRequest, client_ip: str = "") -> None:
        session = self._load_session(request.session_id)
        session_email = str(session.get("email") or "").strip()
        if not session_email or session_email != request.email:
            raise BadRequestError(
                "Email does not match this verification session",
                code="EMAIL_MISMATCH",
            )
        if str(session.get("role") or "student") == "evaluator":
            validate_nxtwave_email(request.email)
        if session.get("email_verified"):
            raise BadRequestError("Email is already verified", code="ALREADY_VERIFIED")

        self._enforce_rate_limit(
            "ip",
            client_ip or "",
            max_events=ip_otp_sends_per_hour(),
        )
        self._enforce_rate_limit(
            "email",
            request.email,
            max_events=email_otp_sends_per_hour(),
        )

        last_sent = session.get("email_last_sent_at")
        if last_sent:
            elapsed = self._now() - parse_to_ist(last_sent)
            if elapsed < RESEND_COOLDOWN:
                wait = int((RESEND_COOLDOWN - elapsed).total_seconds()) + 1
                raise TooManyRequestsError(
                    f"Wait {wait} seconds before requesting another code",
                    code="RESEND_COOLDOWN",
                )

        code = self._generate_otp()
        now = self._now()
        self.email_service.send_verification_code(request.email, code)
        self.firebase.update_document(
            SESSIONS,
            request.session_id,
            {
                "email_code_hash": hash_otp(code),
                "email_code_expires_at": (now + OTP_TTL).isoformat(),
                "email_attempts": 0,
                "email_last_sent_at": now.isoformat(),
            },
        )

    def verify_email_otp(self, request: EmailVerifyOtpRequest) -> None:
        session = self._load_session(request.session_id)
        if session.get("email_verified"):
            return

        stored_hash = session.get("email_code_hash")
        expires_at = session.get("email_code_expires_at")
        if not stored_hash or not expires_at:
            raise BadRequestError("No verification code has been sent", code="NO_CODE")
        if parse_to_ist(expires_at) < self._now():
            self.firebase.update_document(
                SESSIONS,
                request.session_id,
                {"email_code_hash": None, "email_code_expires_at": None},
            )
            raise BadRequestError("Verification code has expired", code="EXPIRED")

        attempts = int(session.get("email_attempts") or 0)
        if attempts >= MAX_VERIFY_ATTEMPTS:
            self.firebase.update_document(
                SESSIONS,
                request.session_id,
                {"email_code_hash": None, "email_code_expires_at": None},
            )
            raise TooManyRequestsError(
                "Too many incorrect attempts. Request a new code.",
                code="TOO_MANY_ATTEMPTS",
            )

        if not otp_matches(request.code, stored_hash):
            next_attempts = attempts + 1
            update: dict[str, Any] = {"email_attempts": next_attempts}
            if next_attempts >= MAX_VERIFY_ATTEMPTS:
                update["email_code_hash"] = None
                update["email_code_expires_at"] = None
                self.firebase.update_document(SESSIONS, request.session_id, update)
                raise TooManyRequestsError(
                    "Too many incorrect attempts. Request a new code.",
                    code="TOO_MANY_ATTEMPTS",
                )
            self.firebase.update_document(SESSIONS, request.session_id, update)
            raise BadRequestError("Invalid verification code", code="INVALID_CODE")

        self.firebase.update_document(
            SESSIONS,
            request.session_id,
            {
                "email_verified": True,
                "email_code_hash": None,
                "email_code_expires_at": None,
                "email_attempts": 0,
            },
        )

    def start_staff_profile(self, user_id: str, request: StaffProfileStartRequest) -> str:
        """Open an email code session for a Super Admin-created login."""
        user = self._require_staff_profile(user_id)
        account_email = str(user.get("email") or "").strip().lower()
        if request.email != account_email:
            raise ForbiddenError(
                "Email must be the address this account signs in with",
                code="EMAIL_MISMATCH",
            )
        session_id = new_uuid()
        now = self._now()
        self.firebase.set_document(
            SESSIONS,
            session_id,
            self._new_session_doc(
                request.email,
                None,
                now,
                role=str(user.get("role") or "admin"),
                purpose=PURPOSE_STAFF_PROFILE,
                user_id=user_id,
            ),
        )
        return session_id

    def complete_staff_profile(
        self, user_id: str, request: StaffProfileCompleteRequest
    ) -> dict[str, Any]:
        """
        Store employee ID and mobile once the email code is verified.

        Email code only: the mobile is saved as a plain field, with
        ``phone_verified`` false, here and in the auth service.
        """
        user = self._require_staff_profile(user_id)
        session = self._load_session(request.session_id)
        self._assert_purpose(session, PURPOSE_STAFF_PROFILE)
        if str(session.get("user_id") or "") != user_id:
            raise ForbiddenError(
                "This verification session belongs to another account",
                code="SESSION_INVALID",
            )
        email_on = self._email_code_on(str(user.get("role") or "admin"))
        if email_on and not session.get("email_verified"):
            raise ForbiddenError(
                "Email must be verified before this profile can be saved",
                code="NOT_VERIFIED",
            )
        session_email = str(session.get("email") or "").strip()
        if session_email != request.email:
            raise ForbiddenError(
                "Submitted email does not match the verified email",
                code="IDENTIFIER_MISMATCH",
            )
        account_email = str(user.get("email") or "").strip().lower()
        if request.email != account_email:
            raise ForbiddenError(
                "Email must be the address this account signs in with",
                code="EMAIL_MISMATCH",
            )
        self._assert_phone_available(request.mobile_number, user_id)
        employee_id = request.employee_id.strip()
        taken = self.user_service.find_by_field("employee_id", employee_id)
        if taken and taken.get("id") != user_id:
            raise ConflictError("Employee ID is already registered", code="EMPLOYEE_ID_TAKEN")

        # Must reach the auth service: its login checks profile_completed too.
        # Sent first, so a failure leaves the profile open in both places.
        self.user_service.auth_service.update_user(
            user_id,
            {
                "profile_completed": True,
                "employee_id": employee_id,
                "mobile_number": ten_digit_mobile(request.mobile_number),
                "email_verified": email_on,
                "phone_verified": False,
            },
        )
        self.user_service.update_user(
            user_id,
            {
                "mobile_no": request.mobile_number,
                "employee_id": employee_id,
                "email_verified": email_on,
                "phone_verified": False,
                "profile_completed": True,
            },
        )
        self.firebase.delete_document(SESSIONS, request.session_id)
        return {
            "message": "Profile completed. You can use the screens for your role.",
            "profile_completed": True,
            "email": request.email,
            "mobile_no": request.mobile_number,
            "employee_id": employee_id,
            "email_verified": email_on,
            "phone_verified": False,
        }

    def _email_code_on(self, role: str) -> bool:
        """The auth service's email switch for this role; on when it can't be read."""
        key = "application_access" if role in ("admin", "custom") else role
        config = self.user_service.auth_service.fetch_registration_config()
        switches = (config or {}).get(key)
        if not isinstance(switches, dict):
            return True
        return switches.get("email_verification_enabled") is not False

    def _require_staff_profile(self, user_id: str) -> dict[str, Any]:
        user = self.user_service.get_user(user_id)
        if not user:
            raise NotFoundError("User not found", code="USER_NOT_FOUND")
        if user.get("role") not in ("admin", "custom"):
            raise ForbiddenError(
                "This account does not need profile setup",
                code="PROFILE_NOT_REQUIRED",
            )
        if user.get("profile_completed") is not False:
            raise ConflictError("Profile is already complete", code="PROFILE_ALREADY_COMPLETE")
        return user

    def _assert_phone_available(
        self, phone: str, user_id: str, *, code: str = "PHONE_TAKEN"
    ) -> None:
        matches = [self.user_service.find_by_field("mobile_no", phone)]
        national = phone[3:] if phone.startswith("+91") and len(phone) == 13 else ""
        if national:
            matches.append(self.user_service.find_by_field("mobile_no", national))
        for match in matches:
            if match and match.get("id") != user_id:
                raise ConflictError(
                    "An account with this mobile number already exists",
                    code=code,
                )

    # ----- Student first-login profile (V2 sign-up) --------------------------

    @staticmethod
    def _assert_purpose(session: dict[str, Any], expected: str) -> None:
        purpose = str(session.get("purpose") or "")
        if purpose != expected:
            raise BadRequestError(
                "This verification session cannot be used for this action",
                code="PURPOSE_MISMATCH",
            )

    def _load_session(self, session_id: str) -> dict[str, Any]:
        doc = self.firebase.get_document(SESSIONS, session_id)
        if not doc:
            raise NotFoundError("Verification session not found", code="SESSION_NOT_FOUND")
        expires_at = doc.get("expires_at")
        if expires_at and parse_to_ist(expires_at) < self._now():
            self.firebase.delete_document(SESSIONS, session_id)
            raise BadRequestError("Verification session has expired", code="SESSION_EXPIRED")
        return doc

    def _enforce_rate_limit(self, kind: str, identifier: str, *, max_events: int) -> None:
        if max_events <= 0:
            return
        cleaned = (identifier or "").strip()
        if not cleaned or cleaned.lower() == "unknown":
            # Missing / shared placeholder IPs must not block an entire event.
            return
        key = hashlib.sha256(f"{kind}:{cleaned}".encode()).hexdigest()
        now = self._now()
        cutoff = now - RATE_WINDOW
        doc = self.firebase.get_document(RATE_LIMITS, key) or {"events": []}
        events = []
        for stamp in doc.get("events") or []:
            try:
                if parse_to_ist(stamp) >= cutoff:
                    events.append(stamp)
            except (TypeError, ValueError):
                continue
        if len(events) >= max_events:
            raise TooManyRequestsError(
                "Too many verification requests. Try again later.",
                code="RATE_LIMITED",
            )
        events.append(now.isoformat())
        self.firebase.set_document(
            RATE_LIMITS,
            key,
            {"kind": kind, "events": events, "updated_at": now.isoformat()},
        )
