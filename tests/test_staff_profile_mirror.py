"""The staff first-login profile is done on the auth service and copied to users/{id}."""

import time
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.exceptions import InfrastructureError
from app.main import app
from app.services.auth_mirror_service import AuthMirrorService
from tests.signup_v2_fakes import FakeFirebase

STAFF_ID = "staff-1"


def _doc(**overrides):
    doc = {
        "email": "sita@example.com",
        "name": "Sita Rao",
        "role": "admin",
        "employee_id": None,
        "mobile_no": None,
        "email_verified": False,
        "phone_verified": False,
        "profile_completed": False,
    }
    doc.update(overrides)
    return doc


def _remote(**overrides):
    user = {
        "id": STAFF_ID,
        "email": "sita@example.com",
        "role": "admin",
        "employee_id": "EMP-7",
        "mobile_number": "9876543210",
        "email_verified": True,
        "phone_verified": False,
        "profile_completed": True,
    }
    user.update(overrides)
    return user


def _claims(role="admin", **overrides):
    # The access token was issued before the profile was done.
    claims = {"sub": STAFF_ID, "role": role, "profile_completed": False, "iat": int(time.time())}
    claims.update(overrides)
    return claims


def _mirror(doc, remote):
    firebase = FakeFirebase()
    firebase.set_document("users", STAFF_ID, doc)
    client = MagicMock()
    client.fetch_user.return_value = remote
    return AuthMirrorService(firebase=firebase, client=client), firebase, client


@pytest.mark.parametrize("role", ["admin", "custom"])
def test_finished_profile_is_copied_once(role):
    mirror, firebase, client = _mirror(_doc(role=role), _remote(role=role))

    user = mirror.ensure_user(_claims(role))

    assert user["profile_completed"] is True
    saved = firebase.get_document("users", STAFF_ID)
    assert {name: saved[name] for name in _doc()} == {
        **_doc(role=role),
        "employee_id": "EMP-7",
        "mobile_no": "+919876543210",
        "email_verified": True,
        "phone_verified": False,
        "profile_completed": True,
    }
    client.fetch_user.assert_called_once_with(STAFF_ID)

    # Done: the next request reads Firestore only.
    mirror.ensure_user(_claims(role))
    client.fetch_user.assert_called_once_with(STAFF_ID)


def test_profile_not_finished_on_the_auth_service_changes_nothing():
    mirror, firebase, client = _mirror(_doc(), _remote(profile_completed=False))

    user = mirror.ensure_user(_claims())

    assert user["profile_completed"] is False
    assert firebase.get_document("users", STAFF_ID)["employee_id"] is None
    client.fetch_user.assert_called_once_with(STAFF_ID)


def test_completed_profile_in_firestore_is_not_overwritten():
    doc = _doc(employee_id="EMP-1", mobile_no="+919000000001", profile_completed=True)
    mirror, firebase, client = _mirror(doc, _remote())

    mirror.ensure_user(_claims())
    # A stale token or a login also saves the auth service user.
    mirror.save(_remote(), user_id=STAFF_ID)

    saved = firebase.get_document("users", STAFF_ID)
    assert (saved["employee_id"], saved["mobile_no"]) == ("EMP-1", "+919000000001")
    client.fetch_user.assert_not_called()


def test_student_is_left_to_the_student_mirror():
    doc = _doc(role="student", product_id=None, university_id=None, batch_id=None)
    mirror, firebase, client = _mirror(doc, _remote(role="student"))

    user = mirror.ensure_user(_claims("student"))

    assert user["profile_completed"] is False
    assert firebase.get_document("users", STAFF_ID)["employee_id"] is None
    client.fetch_user.assert_not_called()


def test_evaluator_is_not_picked_up():
    mirror, _, client = _mirror(_doc(role="evaluator"), _remote(role="evaluator"))

    mirror.ensure_user(_claims("evaluator"))

    client.fetch_user.assert_not_called()


def test_auth_service_down_keeps_the_firestore_doc():
    mirror, firebase, client = _mirror(_doc(), None)
    client.fetch_user.side_effect = InfrastructureError("Auth service is unreachable")

    user = mirror.ensure_user(_claims())

    assert user["profile_completed"] is False
    assert firebase.get_document("users", STAFF_ID)["profile_completed"] is False


@pytest.mark.parametrize(
    "path",
    [
        "/auth/profile/start",
        "/auth/profile/complete",
        "/auth/email/send-otp",
        "/auth/email/verify-otp",
    ],
)
def test_the_backend_profile_routes_are_gone(path):
    assert TestClient(app).post(path, json={}).status_code == 404
