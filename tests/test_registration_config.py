"""Application config: OTP toggles and batched login verification."""

import json
from unittest.mock import MagicMock

import pytest
import requests
from fastapi.testclient import TestClient

from app.dependencies import get_app_settings_service
from app.exceptions import BadRequestError, ForbiddenError
from app.main import app
from app.middleware.auth_middleware import get_super_admin_user
from app.models.user_model import CurrentUser
from app.services.app_settings_service import AppSettingsService, verification_due_for
from app.services.auth_service_client import AuthServiceCallError, AuthServiceClient
from app.services.email_service import RecordingEmailService
from app.services.user_service import UserService
from app.services.verification_service import VerificationService


class FakeFirebase:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], dict] = {}

    def set_document(self, collection, document_id, data):
        self.store[(collection, document_id)] = dict(data)
        return True

    def get_document(self, collection, document_id):
        doc = self.store.get((collection, document_id))
        return dict(doc) if doc is not None else None

    def update_document(self, collection, document_id, data):
        self.store[(collection, document_id)].update(data)
        return True

    def delete_document(self, collection, document_id):
        self.store.pop((collection, document_id), None)
        return True

    def get_collection(self, collection):
        return [
            {"id": doc_id, **data}
            for (coll, doc_id), data in self.store.items()
            if coll == collection
        ]


def _user(user_id, *, created_at, email_verified=False, phone_verified=False, role="student"):
    return {
        "role": role,
        "email": f"{user_id}@example.com",
        "mobile_no": "+919800000000",
        "email_verified": email_verified,
        "phone_verified": phone_verified,
        "verification_required": False,
        "created_at": created_at,
    }


def test_missing_config_keeps_email_verification_on():
    service = AppSettingsService(firebase=FakeFirebase())
    on = {"email_verification_enabled": True}
    assert service.get_registration_config() == {
        "student": on,
        "evaluator": on,
        "application_access": on,
        "email_verification_enabled": True,
    }


def test_a_stored_mobile_flag_is_ignored():
    firebase = FakeFirebase()
    firebase.set_document(
        "app_settings",
        "registration",
        {"student": {"email_verification_enabled": True, "mobile_verification_enabled": True}},
    )
    config = AppSettingsService(firebase=firebase).get_registration_config()
    assert config["student"] == {"email_verification_enabled": True}
    assert "mobile_verification_enabled" not in config


def test_release_asks_the_oldest_waiting_accounts():
    firebase = FakeFirebase()
    firebase.set_document(
        "app_settings",
        "registration",
        {"email_verification_enabled": True, "mobile_verification_enabled": True},
    )
    firebase.set_document("users", "new", _user("new", created_at="2026-08-03T00:00:00+05:30"))
    firebase.set_document("users", "old", _user("old", created_at="2026-08-01T00:00:00+05:30"))
    firebase.set_document("users", "mid", _user("mid", created_at="2026-08-02T00:00:00+05:30"))
    firebase.set_document(
        "users",
        "done",
        _user(
            "done", created_at="2026-07-01T00:00:00+05:30", email_verified=True, phone_verified=True
        ),
    )
    firebase.set_document(
        "users",
        "staff",
        _user(
            "staff",
            created_at="2026-07-01T00:00:00+05:30",
            role="admin",
            email_verified=True,
            phone_verified=True,
        ),
    )
    firebase.set_document(
        "users",
        "legacy",
        {
            "role": "student",
            "email": "legacy@example.com",
            "created_at": "2026-01-01T00:00:00+05:30",
        },
    )

    service = AppSettingsService(firebase=firebase)
    first = service.release_verification(2, released_by="super-1")
    assert first["released_now"] == 2
    assert first["pending_count"] == 1
    assert firebase.get_document("users", "old")["verification_required"] is True
    assert firebase.get_document("users", "mid")["verification_required"] is True
    assert firebase.get_document("users", "new")["verification_required"] is False
    assert firebase.get_document("users", "legacy").get("verification_required") is not True

    second = service.release_verification(20, released_by="super-1")
    assert second["released_now"] == 1
    assert second["pending_count"] == 0
    assert firebase.get_document("users", "new")["verification_required"] is True


def test_release_refuses_when_email_verification_is_off():
    firebase = FakeFirebase()
    firebase.set_document(
        "app_settings",
        "registration",
        {"email_verification_enabled": False, "mobile_verification_enabled": False},
    )
    service = AppSettingsService(firebase=firebase)
    try:
        service.release_verification(20, released_by="super-1")
    except ValueError as exc:
        assert "Turn email verification on" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_each_role_uses_its_own_channels():
    firebase = FakeFirebase()
    firebase.set_document(
        "app_settings",
        "registration",
        {
            "student": {
                "email_verification_enabled": True,
                "mobile_verification_enabled": False,
            },
            "evaluator": {
                "email_verification_enabled": False,
                "mobile_verification_enabled": True,
            },
            "application_access": {
                "email_verification_enabled": True,
                "mobile_verification_enabled": True,
            },
        },
    )
    firebase.set_document(
        "users", "student", _user("student", created_at="2026-08-03T00:00:00+05:30")
    )
    firebase.set_document(
        "users",
        "evaluator",
        _user("evaluator", created_at="2026-08-02T00:00:00+05:30", role="evaluator"),
    )
    firebase.set_document(
        "users",
        "custom",
        _user("custom", created_at="2026-08-01T00:00:00+05:30", role="custom"),
    )
    service = AppSettingsService(firebase=firebase)
    status = service.registration_status()
    # Email code only: the evaluator, with email off, has nothing to verify.
    assert status["pending_count"] == 2
    assert status["student"] == {"email_verification_enabled": True}
    assert status["evaluator"]["email_verification_enabled"] is False

    released_student = {
        "role": "student",
        "email_verified": False,
        "phone_verified": False,
        "verification_required": True,
    }
    released_evaluator = {**released_student, "role": "evaluator"}
    released_admin = {**released_student, "role": "admin"}
    config = service.get_registration_config()
    assert verification_due_for(released_student, config) == {"email": True}
    assert verification_due_for(released_evaluator, config) == {"email": False}
    assert verification_due_for(released_admin, config) == {"email": True}
    assert verification_due_for({**released_student, "role": "super_admin"}, config) == {
        "email": False
    }


def test_login_due_only_after_release_and_only_for_open_channels():
    config = {"email_verification_enabled": True, "mobile_verification_enabled": False}
    waiting = {
        "role": "student",
        "email_verified": False,
        "phone_verified": False,
        "verification_required": False,
    }
    assert verification_due_for(waiting, config) == {"email": False}
    released = {**waiting, "verification_required": True}
    assert verification_due_for(released, config) == {"email": True}


def test_mobile_is_never_due():
    config = {"email_verification_enabled": False, "mobile_verification_enabled": True}
    released = {
        "role": "student",
        "email_verified": True,
        "phone_verified": False,
        "verification_required": True,
    }
    assert verification_due_for(released, config) == {"email": False}


def test_account_verification_requires_the_open_channel():
    firebase = FakeFirebase()
    firebase.set_document(
        "app_settings",
        "registration",
        {"email_verification_enabled": True, "mobile_verification_enabled": False},
    )
    firebase.set_document(
        "users",
        "student-1",
        {
            **_user("student-1", created_at="2026-08-01T00:00:00+05:30"),
            "verification_required": True,
            "email": "ada@example.com",
            "mobile_no": "+919876543210",
        },
    )
    users = UserService(firebase=firebase)
    verification = VerificationService(
        firebase=firebase,
        user_service=users,
        email_service=RecordingEmailService(),
    )
    started = verification.start_account_verification("student-1")
    assert started == {
        "session_id": started["session_id"],
        "email": "ada@example.com",
        "email_required": True,
    }

    try:
        verification.finish_account_verification("student-1", started["session_id"])
    except ForbiddenError as exc:
        assert exc.code == "NOT_VERIFIED"
    else:
        raise AssertionError("expected NOT_VERIFIED")

    firebase.update_document(
        "verification_sessions",
        started["session_id"],
        {"email_verified": True},
    )
    saved = verification.finish_account_verification("student-1", started["session_id"])
    assert saved["email_verified"] is True
    assert saved["phone_verified"] is False
    assert saved["verification_required"] is False


def test_unreleased_account_cannot_start_verification():
    firebase = FakeFirebase()
    firebase.set_document(
        "users",
        "student-1",
        _user("student-1", created_at="2026-08-01T00:00:00+05:30"),
    )
    verification = VerificationService(
        firebase=firebase,
        user_service=UserService(firebase=firebase),
        email_service=RecordingEmailService(),
    )
    try:
        verification.start_account_verification("student-1")
    except ForbiddenError as exc:
        assert exc.code == "VERIFICATION_NOT_REQUIRED"
    else:
        raise AssertionError("expected VERIFICATION_NOT_REQUIRED")


def test_nothing_left_is_already_verified():
    firebase = FakeFirebase()
    firebase.set_document(
        "app_settings",
        "registration",
        {"email_verification_enabled": False, "mobile_verification_enabled": False},
    )
    firebase.set_document(
        "users",
        "student-1",
        {
            **_user("student-1", created_at="2026-08-01T00:00:00+05:30"),
            "verification_required": True,
        },
    )
    verification = VerificationService(
        firebase=firebase,
        user_service=UserService(firebase=firebase),
        email_service=RecordingEmailService(),
    )
    try:
        verification.start_account_verification("student-1")
    except BadRequestError as exc:
        assert exc.code == "ALREADY_VERIFIED"
    else:
        raise AssertionError("expected ALREADY_VERIFIED")


# ----- switches sent to the auth service -------------------------------------

SWITCHES = {
    "student": {"email_verification_enabled": False},
    "evaluator": {"email_verification_enabled": True},
    "application_access": {"email_verification_enabled": False},
}


def _save(service):
    return service.set_registration_config(**SWITCHES, updated_by="super-1")


def test_push_registration_settings_puts_with_secret(monkeypatch):
    monkeypatch.setenv("AUTH_SERVICE_URL", "http://auth.test")
    monkeypatch.setenv("AUTH_SERVICE_INTERNAL_SECRET", "test-secret")
    session = MagicMock()
    session.request.return_value = MagicMock(status_code=200)
    body = {"student": {"email_verification_enabled": False, "mobile_verification_enabled": False}}

    AuthServiceClient(session=session).push_registration_settings(body)

    call = session.request.call_args
    assert call.args == ("PUT", "http://auth.test/internal/settings/registration")
    assert json.loads(call.kwargs["data"]) == body
    assert call.kwargs["headers"]["X-Internal-Secret"] == "test-secret"


def test_switches_go_to_the_auth_service_before_firestore():
    firebase = FakeFirebase()
    saved_when_pushed = []

    def push(settings):
        saved_when_pushed.append(firebase.get_document("app_settings", "registration"))

    auth_service = MagicMock()
    auth_service.push_registration_settings.side_effect = push
    service = AppSettingsService(firebase=firebase, auth_service=auth_service)

    status = _save(service)

    assert saved_when_pushed == [None]

    auth_service.push_registration_settings.assert_called_once_with(
        {
            "student": {"email_verification_enabled": False, "mobile_verification_enabled": False},
            "evaluator": {"email_verification_enabled": True, "mobile_verification_enabled": False},
            "application_access": {
                "email_verification_enabled": False,
                "mobile_verification_enabled": False,
            },
        }
    )
    assert status["student"] == {"email_verification_enabled": False}
    assert status["evaluator"] == {"email_verification_enabled": True}
    assert firebase.get_document("app_settings", "registration")["updated_by"] == "super-1"


def test_nothing_is_saved_when_the_auth_service_fails():
    firebase = FakeFirebase()
    before = {"email_verification_enabled": True, "updated_by": "old"}
    firebase.set_document("app_settings", "registration", before)
    client = AuthServiceClient(session=MagicMock(**{"request.side_effect": requests.Timeout()}))
    service = AppSettingsService(firebase=firebase, auth_service=client)

    with pytest.raises(AuthServiceCallError) as exc:
        _save(service)

    assert exc.value.status_code == 504
    assert exc.value.code == "AUTH_SERVICE_TIMEOUT"
    assert firebase.get_document("app_settings", "registration") == before


@pytest.mark.parametrize(
    "error, status_code, code",
    [
        (requests.ConnectionError(), 502, "AUTH_SERVICE_UNAVAILABLE"),
        (requests.Timeout(), 504, "AUTH_SERVICE_TIMEOUT"),
        (None, 502, "AUTH_SERVICE_SYNC_FAILED"),
    ],
)
def test_save_route_answers_502_or_504_when_the_auth_service_fails(
    monkeypatch, error, status_code, code
):
    monkeypatch.setenv("AUTH_SERVICE_URL", "http://auth.test")
    session = MagicMock()
    if error:
        session.request.side_effect = error
    else:
        session.request.return_value = MagicMock(status_code=400)
        session.request.return_value.json.return_value = {"detail": {"code": "BAD_REQUEST"}}
    firebase = FakeFirebase()
    service = AppSettingsService(firebase=firebase, auth_service=AuthServiceClient(session=session))
    app.dependency_overrides[get_super_admin_user] = lambda: CurrentUser(
        user_id="super-1", email="s@x.com", name="Super", role="super_admin"
    )
    app.dependency_overrides[get_app_settings_service] = lambda: service
    try:
        response = TestClient(app).put("/super-admin/settings/registration", json=SWITCHES)
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == status_code
    assert response.json()["detail"]["code"] == code
    assert firebase.get_document("app_settings", "registration") is None
