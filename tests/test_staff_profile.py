"""First-login email code, mobile and employee ID for Super Admin-created users."""

from unittest.mock import MagicMock

import pytest
import requests

from app.exceptions import ConflictError, ForbiddenError
from app.models.verification_model import StaffProfileCompleteRequest, StaffProfileStartRequest
from app.services.auth_service_client import AuthServiceClient
from app.services.user_service import UserService
from app.services.verification_service import PURPOSE_STAFF_PROFILE, VerificationService


class FakeFirebase:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], dict] = {}

    def set_document(self, collection, document_id, data):
        self.store[(collection, document_id)] = dict(data)
        return True

    def get_document(self, collection, document_id):
        doc = self.store.get((collection, document_id))
        return dict(doc) if doc is not None else None

    def get_collection(self, collection):
        return [
            {"id": doc_id, **data}
            for (coll, doc_id), data in self.store.items()
            if coll == collection
        ]

    def query_collection(self, collection, field, operator, value):
        assert operator == "=="
        return [item for item in self.get_collection(collection) if item.get(field) == value]

    def update_document(self, collection, document_id, data):
        self.store[(collection, document_id)].update(data)
        return True

    def delete_document(self, collection, document_id):
        self.store.pop((collection, document_id), None)
        return True


def _service(auth_service=None) -> tuple[VerificationService, FakeFirebase]:
    firebase = FakeFirebase()
    firebase.set_document(
        "users",
        "staff-1",
        {
            "email": "ada@challazo.com",
            "role": "custom",
            "name": "Ada Editor",
            "profile_completed": False,
        },
    )
    users = UserService(firebase=firebase, auth_service=auth_service or MagicMock())
    return (
        VerificationService(firebase=firebase, user_service=users, email_service=MagicMock()),
        firebase,
    )


def test_staff_profile_needs_the_login_email_code_only():
    service, firebase = _service()
    with pytest.raises(ForbiddenError) as mismatch:
        service.start_staff_profile("staff-1", StaffProfileStartRequest(email="other@challazo.com"))
    assert mismatch.value.code == "EMAIL_MISMATCH"

    # An older frontend may still send the mobile here; it is ignored.
    session_id = service.start_staff_profile(
        "staff-1",
        StaffProfileStartRequest(email="ada@challazo.com", mobile_number="9876543210"),
    )
    session = firebase.get_document("verification_sessions", session_id)
    assert session["purpose"] == PURPOSE_STAFF_PROFILE
    assert not session.get("phone")

    with pytest.raises(ForbiddenError) as unverified:
        service.complete_staff_profile(
            "staff-1",
            StaffProfileCompleteRequest(
                session_id=session_id,
                email="ada@challazo.com",
                mobile_number="+919876543210",
                employee_id="EMP-1",
            ),
        )
    assert unverified.value.code == "NOT_VERIFIED"

    # Only the email code: no phone check stands in the way.
    firebase.update_document("verification_sessions", session_id, {"email_verified": True})
    completed = service.complete_staff_profile(
        "staff-1",
        StaffProfileCompleteRequest(
            session_id=session_id,
            email="ada@challazo.com",
            mobile_number="+919876543210",
            employee_id="EMP-1",
        ),
    )
    assert completed["profile_completed"] is True
    stored = firebase.get_document("users", "staff-1")
    assert stored["employee_id"] == "EMP-1"
    assert stored["mobile_no"] == "+919876543210"
    assert stored["email_verified"] is True
    assert stored["phone_verified"] is False
    assert stored["profile_completed"] is True
    assert firebase.get_document("verification_sessions", session_id) is None


def test_staff_profile_rejects_a_taken_employee_id_or_mobile():
    service, firebase = _service()
    firebase.set_document(
        "users",
        "other",
        {"email": "other@challazo.com", "employee_id": "EMP-9", "mobile_no": "+919111111111"},
    )
    session_id = service.start_staff_profile(
        "staff-1", StaffProfileStartRequest(email="ada@challazo.com")
    )
    firebase.update_document("verification_sessions", session_id, {"email_verified": True})
    with pytest.raises(ConflictError) as taken:
        service.complete_staff_profile(
            "staff-1",
            StaffProfileCompleteRequest(
                session_id=session_id,
                email="ada@challazo.com",
                mobile_number="+919876543210",
                employee_id="EMP-9",
            ),
        )
    assert taken.value.code == "EMPLOYEE_ID_TAKEN"
    with pytest.raises(ConflictError) as phone:
        service.complete_staff_profile(
            "staff-1",
            StaffProfileCompleteRequest(
                session_id=session_id,
                email="ada@challazo.com",
                mobile_number="+919111111111",
                employee_id="EMP-1",
            ),
        )
    assert phone.value.code == "PHONE_TAKEN"
    assert firebase.get_document("users", "staff-1")["profile_completed"] is False


# ----- email switch from the auth service ------------------------------------


def _complete_without_email_code(service, firebase):
    session_id = service.start_staff_profile(
        "staff-1", StaffProfileStartRequest(email="ada@challazo.com")
    )
    return service.complete_staff_profile(
        "staff-1",
        StaffProfileCompleteRequest(
            session_id=session_id,
            email="ada@challazo.com",
            mobile_number="+919876543210",
            employee_id="EMP-1",
        ),
    )


def _switches(application_access_email):
    return {
        "student": {"email_verification_enabled": True},
        "evaluator": {"email_verification_enabled": True},
        "application_access": {"email_verification_enabled": application_access_email},
    }


def test_staff_profile_skips_the_email_code_when_the_auth_service_switch_is_off():
    auth_service = MagicMock()
    auth_service.fetch_registration_config.return_value = _switches(False)
    service, firebase = _service(auth_service)

    completed = _complete_without_email_code(service, firebase)

    assert completed["profile_completed"] is True
    auth_service.fetch_registration_config.assert_called_once_with()


def test_staff_profile_needs_the_email_code_when_the_auth_service_switch_is_on():
    auth_service = MagicMock()
    auth_service.fetch_registration_config.return_value = _switches(True)
    service, firebase = _service(auth_service)

    with pytest.raises(ForbiddenError) as exc:
        _complete_without_email_code(service, firebase)

    assert exc.value.code == "NOT_VERIFIED"


def test_staff_profile_treats_the_switch_as_on_when_the_auth_service_is_down(monkeypatch):
    monkeypatch.setenv("AUTH_SERVICE_URL", "http://auth.test")
    session = MagicMock()
    session.get.side_effect = requests.ConnectionError()
    service, firebase = _service(AuthServiceClient(session=session))

    with pytest.raises(ForbiddenError) as exc:
        _complete_without_email_code(service, firebase)

    assert exc.value.code == "NOT_VERIFIED"
    assert session.get.call_args.args == ("http://auth.test/auth/registration-config",)
