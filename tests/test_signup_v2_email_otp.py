"""Email OTP is mandatory for the V2 student sign-up, whatever the Super Admin toggle says."""

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.exceptions import BadRequestError, ConflictError, ForbiddenError, TooManyRequestsError
from app.models.verification_model import (
    EmailSendOtpRequest,
    EmailVerifyOtpRequest,
    EvaluatorRegisterCompleteRequest,
    RegisterCompleteRequest,
    RegisterStartRequest,
    VerifyPhoneTokenRequest,
)
from app.services.app_settings_service import AppSettingsService
from app.services.email_service import RecordingEmailService
from app.services.user_service import UserService
from app.services.verification_service import MAX_VERIFY_ATTEMPTS, VerificationService
from app.utils.time import IST
from tests.signup_v2_fakes import FakeFirebase, seed_campuses, seed_products

EMAIL = "ada@example.com"
CODE = "123456"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 5, 12, 0, tzinfo=IST)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta) -> None:
        self.now += timedelta(**delta)


def _service():
    firebase = FakeFirebase()
    products = seed_products(firebase)
    seed_campuses(firebase)
    clock = Clock()
    email = RecordingEmailService()
    service = VerificationService(
        firebase=firebase,
        user_service=UserService(firebase=firebase),
        email_service=email,
        now_fn=clock,
        generate_otp_fn=lambda: CODE,
    )
    return service, firebase, products, clock, email


def _toggle_off(firebase, role="student", channel="email_verification_enabled"):
    """Super Admin turns one channel off for one role; everything else stays on."""
    config = {
        key: {"email_verification_enabled": True, "mobile_verification_enabled": True}
        for key in ("student", "evaluator", "application_access")
    }
    config[role][channel] = False
    firebase.set_document("app_settings", "registration", config)


def _send(service, session_id, email=EMAIL):
    service.send_email_otp(EmailSendOtpRequest(session_id=session_id, email=email))


def _verify(service, session_id, code=CODE):
    service.verify_email_otp(EmailVerifyOtpRequest(session_id=session_id, code=code))


def _verified_session(service, email=EMAIL) -> str:
    session_id = service.start(RegisterStartRequest(email=email))
    _send(service, session_id, email)
    _verify(service, session_id)
    return session_id


def _v2_body(session_id, products, email=EMAIL) -> RegisterCompleteRequest:
    return RegisterCompleteRequest(
        session_id=session_id,
        first_name="Ada",
        last_name="Lovelace",
        email=email,
        password="secret123",
        confirm_password="secret123",
        is_nxtwave_student=True,
        product_id=products["NIAT"]["id"],
    )


def test_send_verify_then_complete_succeeds():
    service, firebase, products, _, email = _service()
    session_id = service.start(RegisterStartRequest(email=EMAIL))
    _send(service, session_id)
    assert email.sent_to == [EMAIL]
    _verify(service, session_id, email.pop_last_code())

    created = service.complete(_v2_body(session_id, products))

    assert created["profile_completed"] is False
    user = firebase.get_document("users", "new-student-uid")
    assert user["email"] == EMAIL
    assert user["email_verified"] is True


def test_complete_without_verifying_is_refused():
    service, firebase, products, _, _ = _service()
    session_id = service.start(RegisterStartRequest(email=EMAIL))
    _send(service, session_id)  # code sent but never entered
    with pytest.raises(ForbiddenError) as exc:
        service.complete(_v2_body(session_id, products))
    assert exc.value.code == "NOT_VERIFIED"
    assert firebase.created == []


def test_student_email_toggle_off_still_needs_the_otp():
    service, firebase, products, _, _ = _service()
    _toggle_off(firebase)
    session_id = service.start(RegisterStartRequest(email=EMAIL))
    with pytest.raises(ForbiddenError) as exc:
        service.complete(_v2_body(session_id, products))
    assert exc.value.code == "NOT_VERIFIED"
    assert firebase.created == []

    _send(service, session_id)
    _verify(service, session_id)
    service.complete(_v2_body(session_id, products))
    assert firebase.get_document("users", "new-student-uid")["email_verified"] is True


def test_wrong_code_then_attempt_limit():
    service, firebase, products, _, _ = _service()
    session_id = service.start(RegisterStartRequest(email=EMAIL))
    _send(service, session_id)
    for _ in range(MAX_VERIFY_ATTEMPTS - 1):
        with pytest.raises(BadRequestError) as exc:
            _verify(service, session_id, "000000")
        assert exc.value.code == "INVALID_CODE"
    with pytest.raises(TooManyRequestsError) as exc:
        _verify(service, session_id, "000000")
    assert exc.value.code == "TOO_MANY_ATTEMPTS"

    # The code is burned: even the right one no longer works.
    with pytest.raises(BadRequestError) as exc:
        _verify(service, session_id, CODE)
    assert exc.value.code == "NO_CODE"
    with pytest.raises(ForbiddenError) as exc:
        service.complete(_v2_body(session_id, products))
    assert exc.value.code == "NOT_VERIFIED"


def test_expired_code_is_refused():
    service, _, products, clock, _ = _service()
    session_id = service.start(RegisterStartRequest(email=EMAIL))
    _send(service, session_id)
    clock.advance(minutes=11)
    with pytest.raises(BadRequestError) as exc:
        _verify(service, session_id)
    assert exc.value.code == "EXPIRED"
    with pytest.raises(ForbiddenError) as exc:
        service.complete(_v2_body(session_id, products))
    assert exc.value.code == "NOT_VERIFIED"


def test_resend_before_the_cooldown_is_refused():
    service, _, _, clock, email = _service()
    session_id = service.start(RegisterStartRequest(email=EMAIL))
    _send(service, session_id)
    clock.advance(seconds=30)
    with pytest.raises(TooManyRequestsError) as exc:
        _send(service, session_id)
    assert exc.value.code == "RESEND_COOLDOWN"
    clock.advance(seconds=31)
    _send(service, session_id)
    assert email.sent_to == [EMAIL, EMAIL]


def test_complete_with_a_different_email_is_email_mismatch():
    service, firebase, products, _, _ = _service()
    session_id = _verified_session(service)
    with pytest.raises(ForbiddenError) as exc:
        service.complete(_v2_body(session_id, products, email="eve@example.com"))
    assert exc.value.code == "EMAIL_MISMATCH"
    assert firebase.created == []


def test_changing_the_email_after_verifying_needs_a_new_otp():
    service, firebase, products, _, _ = _service()
    session_id = _verified_session(service)

    # Same session, new email: the earlier verification is dropped.
    service.start(RegisterStartRequest(session_id=session_id, email="eve@example.com"))
    session = firebase.get_document("verification_sessions", session_id)
    assert session["email"] == "eve@example.com"
    assert session["email_verified"] is False
    with pytest.raises(ForbiddenError) as exc:
        service.complete(_v2_body(session_id, products, email="eve@example.com"))
    assert exc.value.code == "NOT_VERIFIED"
    # The old email no longer matches the session either.
    with pytest.raises(ForbiddenError) as exc:
        service.complete(_v2_body(session_id, products))
    assert exc.value.code == "NOT_VERIFIED"

    # A brand-new session for another email starts unverified too.
    other = service.start(RegisterStartRequest(email="bob@example.com"))
    with pytest.raises(ForbiddenError) as exc:
        service.complete(_v2_body(other, products, email="bob@example.com"))
    assert exc.value.code == "NOT_VERIFIED"

    _send(service, session_id, "eve@example.com")
    _verify(service, session_id)
    service.complete(_v2_body(session_id, products, email="eve@example.com"))
    assert firebase.get_document("users", "new-student-uid")["email"] == "eve@example.com"


def test_code_sent_to_the_old_email_does_not_verify_the_new_one():
    service, _, _, clock, _ = _service()
    session_id = service.start(RegisterStartRequest(email=EMAIL))
    _send(service, session_id)
    service.start(RegisterStartRequest(session_id=session_id, email="eve@example.com"))
    with pytest.raises(BadRequestError) as exc:
        _verify(service, session_id)
    assert exc.value.code == "NO_CODE"


def test_registered_email_is_taken_at_register_start():
    service, firebase, _, _, _ = _service()
    firebase.set_document("users", "old", {"email": EMAIL, "role": "student"})
    with pytest.raises(ConflictError) as exc:
        service.start(RegisterStartRequest(email=EMAIL))
    assert exc.value.code == "EMAIL_TAKEN"


def test_v1_body_still_follows_the_toggle():
    """V1 is unchanged: with the student email toggle off it signs up unverified."""
    service, firebase, _, _, _ = _service()
    _toggle_off(firebase)
    session_id = service.start(RegisterStartRequest(email=EMAIL, mobile_number="+919876543210"))
    firebase.update_document("verification_sessions", session_id, {"phone_verified": True})
    service.complete(
        RegisterCompleteRequest(
            session_id=session_id,
            first_name="Ada",
            last_name="Lovelace",
            email=EMAIL,
            university_id="uni-niat",
            batch_id="batch-1",
            niat_id="N-1",
            mobile_number="+919876543210",
            password="secret123",
            confirm_password="secret123",
        )
    )
    user = firebase.get_document("users", "new-student-uid")
    assert user["email_verified"] is False
    assert user["phone_verified"] is True


def test_v1_body_with_toggle_on_still_needs_the_otp():
    service, firebase, _, _, _ = _service()
    session_id = service.start(RegisterStartRequest(email=EMAIL, mobile_number="+919876543210"))
    firebase.update_document("verification_sessions", session_id, {"phone_verified": True})
    with pytest.raises(ForbiddenError) as exc:
        service.complete(
            RegisterCompleteRequest(
                session_id=session_id,
                first_name="Ada",
                last_name="Lovelace",
                email=EMAIL,
                university_id="uni-niat",
                batch_id="batch-1",
                niat_id="N-1",
                mobile_number="+919876543210",
                password="secret123",
                confirm_password="secret123",
            )
        )
    assert exc.value.code == "NOT_VERIFIED"


def test_evaluator_signup_still_follows_its_own_toggle():
    service, firebase, _, _, _ = _service()
    _toggle_off(firebase, role="evaluator")
    session_id = service.start(
        RegisterStartRequest(
            role="evaluator", email="eva@nxtwave.co.in", mobile_number="+919876543210"
        )
    )
    service.verify_phone_token(
        VerifyPhoneTokenRequest(
            session_id=session_id,
            firebase_id_token="x" * 30,
            mobile_number="+919876543210",
        )
    )
    created = service.complete_evaluator(
        EvaluatorRegisterCompleteRequest(
            session_id=session_id,
            first_name="Eva",
            last_name="Lu",
            employee_id="E1",
            email="eva@nxtwave.co.in",
            mobile_number="+919876543210",
            password="secret12",
        )
    )
    assert created["role"] == "evaluator"
    user = firebase.get_document("users", "new-student-uid")
    assert user["email_verified"] is False
    assert user["phone_verified"] is True


def test_public_config_always_says_student_email_is_required():
    firebase = FakeFirebase()
    _toggle_off(firebase)
    service = AppSettingsService(firebase=firebase)

    public = service.get_public_registration_config()
    assert public["student"]["email_verification_enabled"] is True
    assert public["email_verification_enabled"] is True
    assert public["student_signup_email_verification_required"] is True
    assert public["student"]["mobile_verification_enabled"] is True

    # The stored toggle (Super Admin page, V1, login popup) is untouched.
    assert service.get_registration_config()["student"]["email_verification_enabled"] is False


def test_registration_config_endpoint_reports_the_flag():
    from app.dependencies import get_app_settings_service
    from app.main import app

    firebase = FakeFirebase()
    _toggle_off(firebase)
    app.dependency_overrides[get_app_settings_service] = lambda: AppSettingsService(
        firebase=firebase
    )
    try:
        body = TestClient(app).get("/auth/registration-config").json()
    finally:
        app.dependency_overrides.clear()
    assert body["student_signup_email_verification_required"] is True
    assert body["student"]["email_verification_enabled"] is True
    assert body["email_verification_enabled"] is True
    assert body["evaluator"]["email_verification_enabled"] is True
