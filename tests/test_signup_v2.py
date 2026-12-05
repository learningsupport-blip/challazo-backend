"""Short (V2) student sign-up, and the V1 body still working next to it."""

from datetime import datetime

import pytest
from pydantic import ValidationError

from app.exceptions import BadRequestError, ForbiddenError, NotFoundError
from app.models.product_model import ProductUpdateRequest
from app.models.verification_model import RegisterCompleteRequest, RegisterStartRequest
from app.services.email_service import RecordingEmailService
from app.services.product_service import ProductService
from app.services.user_service import UserService
from app.services.verification_service import VerificationService
from app.utils.time import IST
from tests.signup_v2_fakes import FakeFirebase, seed_campuses, seed_products

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=IST)


def _service():
    firebase = FakeFirebase()
    products = seed_products(firebase)
    seed_campuses(firebase)
    service = VerificationService(
        firebase=firebase,
        user_service=UserService(firebase=firebase),
        email_service=RecordingEmailService(),
        now_fn=lambda: NOW,
        generate_otp_fn=lambda: "123456",
    )
    return service, firebase, products


def _email_session(service, firebase, email="ada@example.com", verified=True) -> str:
    """Email-only session, as the V2 page creates it."""
    session_id = service.start(RegisterStartRequest(email=email))
    if verified:
        firebase.update_document("verification_sessions", session_id, {"email_verified": True})
    return session_id


def _v2_body(session_id, **extra) -> RegisterCompleteRequest:
    body = {
        "session_id": session_id,
        "first_name": "Ada",
        "last_name": "Lovelace",
        "email": "ada@example.com",
        "password": "secret123",
        "confirm_password": "secret123",
    }
    body.update(extra)
    return RegisterCompleteRequest(**body)


def test_v2_yes_with_product_creates_an_incomplete_student():
    service, firebase, products = _service()
    session_id = _email_session(service, firebase)
    created = service.complete(
        _v2_body(session_id, is_nxtwave_student=True, product_id=products["NIAT"]["id"])
    )
    assert created["profile_completed"] is False
    user = firebase.get_document("users", "new-student-uid")
    assert user["product_id"] == products["NIAT"]["id"]
    assert user["product_name"] == "NIAT"
    assert user["product_category"] == "NIAT"
    assert user["is_nxtwave_student"] is True
    assert user["role"] == "student"
    assert user["approval_status"] == "approved"
    assert user["profile_completed"] is False
    assert user["email_verified"] is True
    assert user["phone_verified"] is False
    assert user["mobile_no"] is None
    assert "university_id" not in user
    assert firebase.get_document("verification_sessions", session_id) is None


def test_v2_no_puts_the_student_on_general():
    service, firebase, products = _service()
    session_id = _email_session(service, firebase)
    service.complete(
        _v2_body(session_id, is_nxtwave_student=False, product_id=products["NIAT"]["id"])
    )
    user = firebase.get_document("users", "new-student-uid")
    assert user["product_id"] == products["General"]["id"]
    assert user["product_category"] == "GENERAL"
    assert user["is_nxtwave_student"] is False


def test_v2_yes_without_product_is_refused():
    service, firebase, _ = _service()
    session_id = _email_session(service, firebase)
    with pytest.raises(BadRequestError) as exc:
        service.complete(_v2_body(session_id, is_nxtwave_student=True))
    assert exc.value.code == "PRODUCT_ID_REQUIRED"
    assert firebase.created == []


def test_v2_inactive_general_or_unknown_product_is_refused():
    service, firebase, products = _service()
    ProductService(firebase=firebase).update_product(
        products["NxtWave Academy"]["id"], ProductUpdateRequest(is_active=False)
    )
    session_id = _email_session(service, firebase)
    with pytest.raises(BadRequestError) as exc:
        service.complete(
            _v2_body(
                session_id, is_nxtwave_student=True, product_id=products["NxtWave Academy"]["id"]
            )
        )
    assert exc.value.code == "PRODUCT_INACTIVE"
    with pytest.raises(BadRequestError) as exc:
        service.complete(
            _v2_body(session_id, is_nxtwave_student=True, product_id=products["General"]["id"])
        )
    assert exc.value.code == "PRODUCT_NOT_SELECTABLE"
    with pytest.raises(NotFoundError) as exc:
        service.complete(_v2_body(session_id, is_nxtwave_student=True, product_id="nope"))
    assert exc.value.code == "PRODUCT_NOT_FOUND"
    assert firebase.created == []


def test_v2_needs_email_verified_but_not_mobile():
    service, firebase, products = _service()
    session_id = _email_session(service, firebase, verified=False)
    with pytest.raises(ForbiddenError) as exc:
        service.complete(
            _v2_body(session_id, is_nxtwave_student=True, product_id=products["NIAT"]["id"])
        )
    assert exc.value.code == "NOT_VERIFIED"


def test_v2_body_rejects_v1_fields_and_needs_confirm_password():
    with pytest.raises(ValidationError, match="profile completion"):
        _v2_body("session-123", is_nxtwave_student=False, mobile_number="9876543210")
    with pytest.raises(ValidationError, match="confirm_password"):
        RegisterCompleteRequest(
            session_id="session-123",
            first_name="Ada",
            last_name="L",
            email="ada@example.com",
            password="secret123",
            is_nxtwave_student=False,
        )


def test_v1_body_still_needs_its_fields():
    with pytest.raises(ValidationError, match="university_id"):
        RegisterCompleteRequest(
            session_id="session-123",
            first_name="Ada",
            last_name="L",
            email="ada@example.com",
            password="secret123",
            mobile_number="9876543210",
        )


def test_v1_signup_works_unchanged():
    service, firebase, _ = _service()
    session_id = service.start(
        RegisterStartRequest(email="ada@example.com", mobile_number="+919876543210")
    )
    firebase.update_document(
        "verification_sessions",
        session_id,
        {"email_verified": True, "phone_verified": True},
    )
    request = RegisterCompleteRequest(
        session_id=session_id,
        first_name="Ada",
        last_name="Lovelace",
        email="ada@example.com",
        university_id="uni-niat",
        batch_id="batch-1",
        niat_id="N-1",
        mobile_number="+919876543210",
        password="secret123",
        confirm_password="secret123",
    )
    assert request.is_v2 is False
    created = service.complete(request)
    assert "profile_completed" not in created
    user = firebase.get_document("users", "new-student-uid")
    assert user["university_id"] == "uni-niat"
    assert user["batch_id"] == "batch-1"
    assert user["niat_id"] == "N-1"
    assert user["mobile_no"] == "+919876543210"
    assert user["college_type"] == "NIAT"
    assert "product_id" not in user
    assert "profile_completed" not in user
