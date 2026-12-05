"""First-login student profile after the short sign-up, and the PROFILE_INCOMPLETE gate."""

from datetime import datetime
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.exceptions import BadRequestError, ConflictError, ForbiddenError
from app.middleware.auth_middleware import _enforce_profile_ready
from app.models.user_model import CurrentUser
from app.models.verification_model import (
    StudentProfileCompleteRequest,
    StudentProfileStartRequest,
    VerifyPhoneTokenRequest,
)
from app.services.user_service import UserService
from app.services.verification_service import PURPOSE_STUDENT_PROFILE, VerificationService
from app.utils.time import IST
from tests.signup_v2_fakes import FakeFirebase, seed_campuses, seed_products

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=IST)
PHONE = "+919876543210"


def _service(product_name: str = "NIAT"):
    firebase = FakeFirebase()
    products = seed_products(firebase)
    seed_campuses(firebase)
    product = products[product_name]
    firebase.set_document(
        "users",
        "stu-1",
        {
            "email": "ada@example.com",
            "name": "Ada",
            "role": "student",
            "approval_status": "approved",
            "product_id": product["id"],
            "product_name": product["name"],
            "product_category": product["category"],
            "is_nxtwave_student": product["category"] != "GENERAL",
            "mobile_no": None,
            "phone_verified": False,
            "profile_completed": False,
        },
    )
    service = VerificationService(
        firebase=firebase,
        user_service=UserService(firebase=firebase),
        email_service=MagicMock(),
        now_fn=lambda: NOW,
    )
    return service, firebase


def _verified_session(service, firebase, phone=PHONE) -> str:
    started = service.start_student_profile("stu-1", StudentProfileStartRequest(mobile_number=phone))
    service.verify_phone_token(
        VerifyPhoneTokenRequest(
            session_id=started["session_id"],
            firebase_id_token="x" * 30,
            mobile_number=phone,
        )
    )
    return started["session_id"]


def test_start_binds_a_phone_session_to_the_student():
    service, firebase = _service()
    started = service.start_student_profile(
        "stu-1", StudentProfileStartRequest(mobile_number="9876543210")
    )
    assert started["mobile_number"] == PHONE
    assert started["mobile_verification_required"] is True
    assert started["product_category"] == "NIAT"
    session = firebase.get_document("verification_sessions", started["session_id"])
    assert session["purpose"] == PURPOSE_STUDENT_PROFILE
    assert session["user_id"] == "stu-1"
    assert session["phone"] == PHONE


def test_niat_profile_saves_campus_batch_and_niat_id():
    service, firebase = _service("NIAT")
    session_id = _verified_session(service, firebase)
    user = service.complete_student_profile(
        "stu-1",
        StudentProfileCompleteRequest(
            session_id=session_id,
            mobile_number=PHONE,
            university_id="uni-niat",
            batch_id="batch-2",
            niat_id="N-77",
        ),
    )
    assert user["profile_completed"] is True
    assert user["mobile_no"] == PHONE
    assert user["phone_verified"] is True
    assert user["university_id"] == "uni-niat"
    assert user["university"] == "NIAT Hyderabad"
    assert user["batch_id"] == "batch-2"
    assert user["batch_name"] == "2025"
    assert user["niat_id"] == "N-77"
    assert user["college_type"] == "NIAT"
    assert firebase.get_document("verification_sessions", session_id) is None


@pytest.mark.parametrize(
    "fields, code",
    [
        ({"batch_id": "batch-1", "niat_id": "N-1"}, "CAMPUS_REQUIRED"),
        ({"university_id": "uni-niat", "niat_id": "N-1"}, "BATCH_REQUIRED"),
        ({"university_id": "uni-niat", "batch_id": "batch-1"}, "NIAT_ID_REQUIRED"),
        (
            {"university_id": "uni-other", "batch_id": "batch-x", "niat_id": "N-1"},
            "CAMPUS_NOT_NIAT",
        ),
    ],
)
def test_niat_profile_requires_every_field(fields, code):
    service, firebase = _service("NIAT")
    session_id = _verified_session(service, firebase)
    with pytest.raises(BadRequestError) as exc:
        service.complete_student_profile(
            "stu-1",
            StudentProfileCompleteRequest(session_id=session_id, mobile_number=PHONE, **fields),
        )
    assert exc.value.code == code
    assert firebase.get_document("users", "stu-1")["profile_completed"] is False


def test_niat_batch_must_belong_to_the_campus():
    service, firebase = _service("NIAT")
    session_id = _verified_session(service, firebase)
    with pytest.raises(ConflictError) as exc:
        service.complete_student_profile(
            "stu-1",
            StudentProfileCompleteRequest(
                session_id=session_id,
                mobile_number=PHONE,
                university_id="uni-niat",
                batch_id="batch-x",
                niat_id="N-1",
            ),
        )
    assert exc.value.code == "BATCH_UNIVERSITY_MISMATCH"


def test_niat_id_must_be_unique():
    service, firebase = _service("NIAT")
    firebase.set_document("users", "other", {"role": "student", "niat_id": "N-1"})
    session_id = _verified_session(service, firebase)
    with pytest.raises(ConflictError) as exc:
        service.complete_student_profile(
            "stu-1",
            StudentProfileCompleteRequest(
                session_id=session_id,
                mobile_number=PHONE,
                university_id="uni-niat",
                batch_id="batch-1",
                niat_id="N-1",
            ),
        )
    assert exc.value.code == "NIAT_ID_TAKEN"


@pytest.mark.parametrize("product_name", ["NxtWave Academy", "General"])
def test_academy_and_general_need_only_the_mobile(product_name):
    service, firebase = _service(product_name)
    session_id = _verified_session(service, firebase)
    user = service.complete_student_profile(
        "stu-1",
        StudentProfileCompleteRequest(
            session_id=session_id, mobile_number=PHONE, university_id="uni-niat"
        ),
    )
    assert user["profile_completed"] is True
    assert user["mobile_no"] == PHONE
    assert "university_id" not in user
    assert "niat_id" not in user


def test_duplicate_mobile_is_refused_at_start_and_complete():
    service, firebase = _service("General")
    firebase.set_document("users", "other", {"role": "student", "mobile_no": "9876543210"})
    with pytest.raises(ConflictError) as exc:
        service.start_student_profile("stu-1", StudentProfileStartRequest(mobile_number=PHONE))
    assert exc.value.code == "MOBILE_TAKEN"

    firebase.delete_document("users", "other")
    session_id = _verified_session(service, firebase)
    firebase.set_document("users", "late", {"role": "student", "mobile_no": PHONE})
    with pytest.raises(ConflictError) as exc:
        service.complete_student_profile(
            "stu-1", StudentProfileCompleteRequest(session_id=session_id, mobile_number=PHONE)
        )
    assert exc.value.code == "MOBILE_TAKEN"


def test_mobile_must_be_verified_unless_the_channel_is_off():
    service, firebase = _service("General")
    started = service.start_student_profile(
        "stu-1", StudentProfileStartRequest(mobile_number=PHONE)
    )
    request = StudentProfileCompleteRequest(
        session_id=started["session_id"], mobile_number=PHONE
    )
    with pytest.raises(ForbiddenError) as exc:
        service.complete_student_profile("stu-1", request)
    assert exc.value.code == "NOT_VERIFIED"

    firebase.set_document(
        "app_settings",
        "registration",
        {"email_verification_enabled": True, "mobile_verification_enabled": False},
    )
    user = service.complete_student_profile("stu-1", request)
    assert user["profile_completed"] is True
    assert user["phone_verified"] is False


def test_mismatched_mobile_and_completed_profile_are_refused():
    service, firebase = _service("General")
    session_id = _verified_session(service, firebase)
    with pytest.raises(ForbiddenError) as exc:
        service.complete_student_profile(
            "stu-1",
            StudentProfileCompleteRequest(session_id=session_id, mobile_number="+919111111111"),
        )
    assert exc.value.code == "IDENTIFIER_MISMATCH"

    service.complete_student_profile(
        "stu-1", StudentProfileCompleteRequest(session_id=session_id, mobile_number=PHONE)
    )
    with pytest.raises(ConflictError) as exc:
        service.start_student_profile("stu-1", StudentProfileStartRequest(mobile_number=PHONE))
    assert exc.value.code == "PROFILE_ALREADY_COMPLETE"


def test_students_cannot_use_the_staff_profile_and_staff_cannot_use_this_one():
    service, firebase = _service()
    firebase.set_document(
        "users", "staff", {"role": "admin", "email": "s@x.com", "profile_completed": False}
    )
    with pytest.raises(ForbiddenError) as exc:
        service.start_student_profile("staff", StudentProfileStartRequest(mobile_number=PHONE))
    assert exc.value.code == "PROFILE_NOT_REQUIRED"


def _incomplete_student() -> CurrentUser:
    return CurrentUser(
        user_id="stu-1",
        email="ada@example.com",
        role="student",
        name="Ada",
        profile_completed=False,
    )


def test_incomplete_student_gets_profile_incomplete_except_on_setup_routes():
    user = _incomplete_student()
    for path in (
        "/auth/me",
        "/auth/csrf",
        "/auth/student-profile/start",
        "/auth/student-profile/complete",
    ):
        _enforce_profile_ready(user, path)
    for path in ("/hackathons", "/submissions", "/hackathons/catalog"):
        with pytest.raises(HTTPException) as exc:
            _enforce_profile_ready(user, path)
        assert exc.value.status_code == 403
        assert exc.value.detail["code"] == "PROFILE_INCOMPLETE"
        assert "portal linked mobile" in exc.value.detail["message"]


def test_public_setup_routes_work_without_a_login():
    """Product, campus, and batch lists and logout need no session at all."""
    from app.dependencies import get_product_service, get_university_service
    from app.main import app
    from app.services.product_service import ProductService
    from app.services.university_service import UniversityService

    firebase = FakeFirebase()
    seed_products(firebase)
    seed_campuses(firebase)
    app.dependency_overrides[get_product_service] = lambda: ProductService(firebase=firebase)
    app.dependency_overrides[get_university_service] = lambda: UniversityService(
        firebase=firebase
    )
    try:
        client = TestClient(app)
        assert client.get("/products").status_code == 200
        assert client.get("/universities").status_code == 200
        assert client.get("/universities/uni-niat/batches").status_code == 200
        assert client.post("/auth/logout").status_code == 200
    finally:
        app.dependency_overrides.clear()
