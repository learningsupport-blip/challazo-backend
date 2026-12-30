"""OTP hashing, expiry, attempt limits, resend cooldown and send rate limits."""

from datetime import datetime, timedelta

import pytest

from app.exceptions import BadRequestError, TooManyRequestsError
from app.models.verification_model import EmailSendOtpRequest, EmailVerifyOtpRequest
from app.services.email_service import RecordingEmailService
from app.services.user_service import UserService
from app.services.verification_service import PURPOSE_STAFF_PROFILE, VerificationService
from app.utils.otp import generate_otp, hash_otp, otp_matches
from app.utils.phone import normalize_e164
from app.utils.time import IST
from tests.signup_v2_fakes import FakeFirebase

NOW = datetime(2026, 8, 18, 12, 0, tzinfo=IST)


def _service(now: datetime = NOW, otp: str = "123456"):
    firebase = FakeFirebase()
    email = RecordingEmailService()
    service = VerificationService(
        firebase=firebase,
        user_service=UserService(firebase=firebase),
        email_service=email,
        now_fn=lambda: now,
        generate_otp_fn=lambda: otp,
    )
    return service, firebase, email


def _open_session(service, firebase, email="ada@example.com"):
    session_id = f"session-{email}"
    doc = service._new_session_doc(email, None, service._now(), purpose=PURPOSE_STAFF_PROFILE)
    firebase.set_document("verification_sessions", session_id, doc)
    return session_id


def test_generate_otp_is_six_digits():
    code = generate_otp()
    assert len(code) == 6
    assert code.isdigit()


def test_otp_hash_is_not_plaintext_and_matches_constant_time():
    hashed = hash_otp("123456")
    assert hashed != "123456"
    assert otp_matches("123456", hashed)
    assert not otp_matches("654321", hashed)


def test_normalize_e164_indian_national_number():
    assert normalize_e164("9876543210") == "+919876543210"


def test_email_otp_expiry_and_invalid_code():
    service, firebase, email = _service()
    session_id = _open_session(service, firebase)
    service.send_email_otp(EmailSendOtpRequest(session_id=session_id, email="ada@example.com"))
    assert email.sent_to == ["ada@example.com"]
    assert email.pop_last_code() == "123456"

    with pytest.raises(BadRequestError) as invalid:
        service.verify_email_otp(EmailVerifyOtpRequest(session_id=session_id, code="000000"))
    assert invalid.value.code == "INVALID_CODE"

    service._now = lambda: NOW + timedelta(minutes=11)
    with pytest.raises(BadRequestError) as expired:
        service.verify_email_otp(EmailVerifyOtpRequest(session_id=session_id, code="123456"))
    assert expired.value.code == "EXPIRED"


def test_email_otp_too_many_attempts_invalidates_code():
    service, firebase, _ = _service()
    session_id = _open_session(service, firebase)
    service.send_email_otp(EmailSendOtpRequest(session_id=session_id, email="ada@example.com"))
    for _ in range(4):
        with pytest.raises(BadRequestError):
            service.verify_email_otp(EmailVerifyOtpRequest(session_id=session_id, code="000000"))
    with pytest.raises(TooManyRequestsError) as exc:
        service.verify_email_otp(EmailVerifyOtpRequest(session_id=session_id, code="000000"))
    assert exc.value.code == "TOO_MANY_ATTEMPTS"
    assert firebase.get_document("verification_sessions", session_id)["email_code_hash"] is None


def test_resend_cooldown():
    service, firebase, _ = _service()
    payload = EmailSendOtpRequest(
        session_id=_open_session(service, firebase), email="ada@example.com"
    )
    service.send_email_otp(payload)
    with pytest.raises(TooManyRequestsError) as exc:
        service.send_email_otp(payload)
    assert exc.value.code == "RESEND_COOLDOWN"


def test_shared_ip_allows_many_different_emails():
    """Campus NAT: many users, one public IP — must not hit RATE_LIMITED."""
    service, firebase, email = _service()
    for index in range(8):
        address = f"staff{index}@example.com"
        service.send_email_otp(
            EmailSendOtpRequest(
                session_id=_open_session(service, firebase, address), email=address
            ),
            client_ip="203.0.113.10",
        )
    assert email.sent_to == [f"staff{i}@example.com" for i in range(8)]


def test_same_email_still_limited_to_five_sends_per_hour():
    current = {"t": NOW}
    service, firebase, _ = _service()
    service._now = lambda: current["t"]
    payload = EmailSendOtpRequest(
        session_id=_open_session(service, firebase), email="ada@example.com"
    )
    for _ in range(5):
        service.send_email_otp(payload, client_ip="203.0.113.10")
        current["t"] = current["t"] + timedelta(minutes=2)
    with pytest.raises(TooManyRequestsError) as exc:
        service.send_email_otp(payload, client_ip="203.0.113.10")
    assert exc.value.code == "RATE_LIMITED"


def test_low_ip_cap_still_blocks_when_configured(monkeypatch):
    monkeypatch.setenv("OTP_MAX_SENDS_PER_IP_PER_HOUR", "2")
    service, firebase, _ = _service()
    for index in range(3):
        address = f"user{index}@example.com"
        payload = EmailSendOtpRequest(
            session_id=_open_session(service, firebase, address), email=address
        )
        if index < 2:
            service.send_email_otp(payload, client_ip="203.0.113.10")
            continue
        with pytest.raises(TooManyRequestsError) as exc:
            service.send_email_otp(payload, client_ip="203.0.113.10")
    assert exc.value.code == "RATE_LIMITED"
