"""Super Admin registration settings, forwarded to the auth service."""

import json
from unittest.mock import MagicMock

import pytest
import requests
from fastapi.testclient import TestClient

from app.dependencies import get_app_settings_service
from app.main import app
from app.middleware.auth_middleware import get_super_admin_user
from app.models.user_model import CurrentUser, UserResponse
from app.services.app_settings_service import AppSettingsService
from app.services.auth_service_client import AuthServiceCallError, AuthServiceClient

AUTH_URL = "http://auth.test"

SWITCHES = {
    "student": {"email_verification_enabled": False},
    "evaluator": {"email_verification_enabled": True},
    "application_access": {"email_verification_enabled": False},
}

STATUS = {
    "student": {"email_verification_enabled": False, "mobile_verification_enabled": False},
    "evaluator": {"email_verification_enabled": True, "mobile_verification_enabled": False},
    "application_access": {
        "email_verification_enabled": False,
        "mobile_verification_enabled": False,
    },
    "email_verification_enabled": False,
    "mobile_verification_enabled": False,
    "pending_count": 4,
    "released_count": 2,
    "released_now": 0,
}


class FakeFirebase:
    """Records writes: the settings routes must not make any."""

    def __init__(self) -> None:
        self.writes: list[tuple] = []

    def set_document(self, *args):
        self.writes.append(("set", *args))

    def update_document(self, *args):
        self.writes.append(("update", *args))


@pytest.fixture(autouse=True)
def _auth_env(monkeypatch):
    monkeypatch.setenv("AUTH_SERVICE_URL", AUTH_URL)
    monkeypatch.setenv("AUTH_SERVICE_INTERNAL_SECRET", "test-secret")
    yield
    app.dependency_overrides.clear()


def _reply(status_code, body=None):
    response = MagicMock(status_code=status_code)
    if body is None:
        response.json.side_effect = ValueError("no json")
    else:
        response.json.return_value = body
    return response


def _session(reply):
    session = MagicMock()
    if isinstance(reply, Exception):
        session.request.side_effect = reply
    else:
        session.request.return_value = reply
    return session


def _sent(session):
    call = session.request.call_args
    body = json.loads(call.kwargs["data"]) if call.kwargs.get("data") else None
    return call.args, body, call.kwargs["headers"]


def _api(session):
    """A client for the settings routes, with the auth service on ``session``."""
    firebase = FakeFirebase()
    service = AppSettingsService(firebase=firebase, auth_service=AuthServiceClient(session=session))
    app.dependency_overrides[get_super_admin_user] = lambda: CurrentUser(
        user_id="super-1", email="super@challazo.in", name="Super", role="super_admin"
    )
    app.dependency_overrides[get_app_settings_service] = lambda: service
    return TestClient(app), firebase


# ----- forwarding ------------------------------------------------------------


def test_get_reads_the_switches_from_the_auth_service():
    session = _session(_reply(200, STATUS))
    client, firebase = _api(session)

    response = client.get("/super-admin/settings/registration")

    assert response.status_code == 200
    assert response.json() == {
        "student": {"email_verification_enabled": False},
        "evaluator": {"email_verification_enabled": True},
        "application_access": {"email_verification_enabled": False},
        "email_verification_enabled": False,
        "pending_count": 4,
        "released_count": 2,
        "released_now": 0,
    }
    args, body, headers = _sent(session)
    assert args == ("GET", f"{AUTH_URL}/internal/settings/registration")
    assert body is None
    assert headers["X-Internal-Secret"] == "test-secret"
    assert firebase.writes == []


def test_put_sends_the_switches_with_mobile_off_and_saves_nothing_here():
    session = _session(_reply(200, STATUS))
    client, firebase = _api(session)

    response = client.put("/super-admin/settings/registration", json=SWITCHES)

    assert response.status_code == 200
    assert response.json()["pending_count"] == 4
    args, body, headers = _sent(session)
    assert args == ("PUT", f"{AUTH_URL}/internal/settings/registration")
    assert body == {
        "student": {"email_verification_enabled": False, "mobile_verification_enabled": False},
        "evaluator": {"email_verification_enabled": True, "mobile_verification_enabled": False},
        "application_access": {
            "email_verification_enabled": False,
            "mobile_verification_enabled": False,
        },
    }
    assert headers["X-Internal-Secret"] == "test-secret"
    assert firebase.writes == []


def test_release_sends_the_batch_and_the_super_admin_email():
    session = _session(_reply(200, {**STATUS, "released_now": 2}))
    client, firebase = _api(session)

    response = client.post("/super-admin/settings/registration/release", json={"batch_size": 20})

    assert response.status_code == 200
    assert response.json()["released_now"] == 2
    args, body, _ = _sent(session)
    assert args == ("POST", f"{AUTH_URL}/internal/settings/registration/release")
    assert body == {"batch_size": 20, "released_by": "super@challazo.in"}
    assert firebase.writes == []


def test_release_keeps_the_auth_service_message_on_a_400():
    message = "Turn email verification on before sending it to users"
    session = _session(_reply(400, {"detail": {"code": "BAD_REQUEST", "message": message}}))
    client, _ = _api(session)

    response = client.post("/super-admin/settings/registration/release", json={"batch_size": 20})

    assert response.status_code == 400
    assert response.json() == {"detail": message}


def test_release_batch_size_is_still_checked_here():
    session = _session(_reply(200, STATUS))
    client, _ = _api(session)

    response = client.post("/super-admin/settings/registration/release", json={"batch_size": 0})

    assert response.status_code == 422
    session.request.assert_not_called()


# ----- auth service errors ---------------------------------------------------


@pytest.mark.parametrize(
    "method, path, body",
    [
        ("GET", "/super-admin/settings/registration", None),
        ("PUT", "/super-admin/settings/registration", SWITCHES),
        ("POST", "/super-admin/settings/registration/release", {"batch_size": 20}),
    ],
)
@pytest.mark.parametrize(
    "reply, status_code, code",
    [
        (requests.ConnectionError(), 502, "AUTH_SERVICE_UNAVAILABLE"),
        (requests.Timeout(), 504, "AUTH_SERVICE_TIMEOUT"),
        (_reply(500), 502, "AUTH_SERVICE_SYNC_FAILED"),
        (_reply(200), 502, "AUTH_SERVICE_SYNC_FAILED"),
    ],
)
def test_routes_answer_502_or_504_when_the_auth_service_fails(
    method, path, body, reply, status_code, code
):
    client, firebase = _api(_session(reply))

    response = client.request(method, path, json=body)

    assert response.status_code == status_code
    assert response.json()["detail"]["code"] == code
    assert firebase.writes == []


def test_a_put_the_auth_service_refuses_is_a_400_with_its_message():
    message = "student: must not be null"
    client = AuthServiceClient(
        session=_session(_reply(400, {"detail": {"code": "VALIDATION_ERROR", "message": message}}))
    )

    with pytest.raises(AuthServiceCallError) as exc:
        client.save_registration_settings({})

    assert (exc.value.status_code, exc.value.code, exc.value.detail) == (
        400,
        "VALIDATION_ERROR",
        message,
    )


# ----- public registration config (staff profile) ---------------------------


def test_fetch_registration_config_reads_the_public_route():
    session = MagicMock()
    session.get.return_value = _reply(200, STATUS)

    assert AuthServiceClient(session=session).fetch_registration_config() == STATUS
    assert session.get.call_args.args == (f"{AUTH_URL}/auth/registration-config",)


@pytest.mark.parametrize(
    "outcome",
    [requests.ConnectionError(), requests.Timeout(), _reply(503), _reply(200)],
)
def test_fetch_registration_config_is_none_when_it_cannot_be_read(outcome):
    session = MagicMock()
    if isinstance(outcome, Exception):
        session.get.side_effect = outcome
    else:
        session.get.return_value = outcome

    assert AuthServiceClient(session=session).fetch_registration_config() is None


# ----- removed from the backend ----------------------------------------------


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/auth/registration-config"),
        ("POST", "/auth/verification/start"),
        ("POST", "/auth/verification/complete"),
    ],
)
def test_the_old_verification_routes_are_gone(method, path):
    assert TestClient(app).request(method, path).status_code == 404


def test_profile_has_no_verification_due():
    assert "verification_due" not in UserResponse.model_fields
