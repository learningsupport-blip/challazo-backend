"""The Super Admin Profile Password, kept by the auth service (mocked here)."""

import json
from unittest.mock import MagicMock

import pytest
import requests
from fastapi.testclient import TestClient

from app.dependencies import get_app_settings_service, get_hackathon_service
from app.main import app
from app.middleware.auth_middleware import get_super_admin_user
from app.models.user_model import CurrentUser
from app.services.app_settings_service import AppSettingsService
from app.services.auth_service_client import AuthServiceCallError, AuthServiceClient
from app.utils.seeder import DatabaseSeeder

AUTH_URL = "http://auth.test"
PATH = f"{AUTH_URL}/internal/settings/profile-password"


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


def _refused(status_code, code, message="x"):
    return _reply(status_code, {"detail": {"code": code, "message": message}})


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
    return call.args[0], call.args[1], body


def _service(session, firebase=None):
    return AppSettingsService(
        firebase=firebase or MagicMock(), auth_service=AuthServiceClient(session=session)
    )


def _client(service, hackathons=None):
    app.dependency_overrides[get_super_admin_user] = lambda: CurrentUser(
        user_id="super-1", email="super@challazo.in", name="Super", role="super_admin"
    )
    app.dependency_overrides[get_app_settings_service] = lambda: service
    app.dependency_overrides[get_hackathon_service] = lambda: hackathons or MagicMock()
    return TestClient(app)


# ----- settings page -----------------------------------------------------------


@pytest.mark.parametrize(
    "stored, configured, hint",
    [
        ({"configured": True, "is_default": True}, True, "12345678"),
        ({"configured": True, "is_default": False}, True, None),
        ({"configured": False, "is_default": False}, False, None),
    ],
)
def test_settings_page_reads_the_auth_service(stored, configured, hint):
    session = _session(_reply(200, stored))

    response = _client(_service(session)).get("/super-admin/settings")

    assert response.status_code == 200
    body = response.json()
    assert body["profile_password_configured"] is configured
    assert body["default_profile_password_hint"] == hint
    assert body["reset_confirm_phrase"] == "RESET"
    assert _sent(session)[:2] == ("GET", PATH)


def test_settings_page_still_loads_when_the_auth_service_is_down():
    session = _session(requests.ConnectionError())

    body = _client(_service(session)).get("/super-admin/settings").json()

    assert body["profile_password_configured"] is True
    assert body["default_profile_password_hint"] is None


# ----- verify ------------------------------------------------------------------


def test_verify_ok():
    session = _session(_reply(200, {"valid": True}))

    assert _service(session).verify_profile_password("s3cret-pass") is True
    assert _sent(session) == ("POST", f"{PATH}/verify", {"password": "s3cret-pass"})


@pytest.mark.parametrize(
    "reply",
    [_reply(200, {"valid": False}), _refused(400, "PROFILE_PASSWORD_INCORRECT")],
)
def test_verify_wrong(reply):
    assert _service(_session(reply)).verify_profile_password("wrong-pass") is False


@pytest.mark.parametrize(
    "reply, status_code, code",
    [
        (requests.ConnectionError(), 502, "AUTH_SERVICE_UNAVAILABLE"),
        (requests.Timeout(), 504, "AUTH_SERVICE_TIMEOUT"),
        (_reply(500), 502, "AUTH_SERVICE_SYNC_FAILED"),
        (_reply(200), 502, "AUTH_SERVICE_SYNC_FAILED"),
        # A refused X-Internal-Secret is not a wrong password.
        (_refused(401, "INVALID_INTERNAL_SECRET"), 502, "AUTH_SERVICE_SYNC_FAILED"),
    ],
)
def test_verify_fails_closed_when_the_auth_service_cannot_check(reply, status_code, code):
    with pytest.raises(AuthServiceCallError) as exc:
        _service(_session(reply)).verify_profile_password("s3cret-pass")

    assert (exc.value.status_code, exc.value.code) == (status_code, code)
    assert "could not be checked" in exc.value.detail


def test_reset_database_deletes_nothing_when_the_auth_service_is_down():
    firebase = MagicMock()
    client = _client(_service(_session(requests.ConnectionError()), firebase))

    response = client.post(
        "/super-admin/settings/reset-database",
        json={"profile_password": "s3cret-pass", "confirm_phrase": "RESET"},
    )

    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "AUTH_SERVICE_UNAVAILABLE"
    firebase.get_collection.assert_not_called()
    firebase.delete_documents.assert_not_called()


def test_reset_database_with_a_wrong_password_keeps_the_old_message():
    firebase = MagicMock()
    client = _client(_service(_session(_reply(200, {"valid": False})), firebase))

    response = client.post(
        "/super-admin/settings/reset-database",
        json={"profile_password": "wrong-pass", "confirm_phrase": "RESET"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Profile password is incorrect"
    firebase.delete_documents.assert_not_called()


def test_delete_hackathon_runs_nothing_when_the_auth_service_is_down():
    hackathons = MagicMock()
    client = _client(_service(_session(requests.Timeout())), hackathons)

    response = client.post(
        "/super-admin/settings/hackathons/h-1/delete",
        json={"profile_password": "s3cret-pass", "confirm_name": "Spring"},
    )

    assert response.status_code == 504
    assert response.json()["detail"]["code"] == "AUTH_SERVICE_TIMEOUT"
    hackathons.purge_hackathon.assert_not_called()


def test_locked_is_passed_on_as_429():
    locked = _refused(429, "PROFILE_PASSWORD_LOCKED", "Too many wrong tries. Wait 15 minutes.")
    hackathons = MagicMock()
    client = _client(_service(_session(locked)), hackathons)

    response = client.post(
        "/super-admin/settings/hackathons/h-1/delete",
        json={"profile_password": "s3cret-pass", "confirm_name": "Spring"},
    )

    assert response.status_code == 429
    assert response.json()["detail"] == {
        "code": "PROFILE_PASSWORD_LOCKED",
        "message": "Too many wrong tries. Wait 15 minutes.",
    }
    hackathons.purge_hackathon.assert_not_called()


# ----- change ------------------------------------------------------------------


CHANGE = {
    "current_profile_password": "old-pass-1",
    "new_profile_password": "new-pass-2",
    "confirm_new_profile_password": "new-pass-2",
}


def test_change_ok():
    session = _session(_reply(200, {"is_default": False}))
    firebase = MagicMock()

    response = _client(_service(session, firebase)).post(
        "/super-admin/settings/change-profile-password", json=CHANGE
    )

    assert response.status_code == 200
    assert response.json() == {"message": "Profile password changed successfully"}
    assert _sent(session) == (
        "PUT",
        PATH,
        {"current_password": "old-pass-1", "new_password": "new-pass-2", "changed_by": "super-1"},
    )
    firebase.set_document.assert_not_called()


def test_change_wrong_current_password_keeps_the_old_message():
    session = _session(_refused(400, "PROFILE_PASSWORD_INCORRECT"))

    response = _client(_service(session)).post(
        "/super-admin/settings/change-profile-password", json=CHANGE
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Current profile password is incorrect"


@pytest.mark.parametrize("status_code", [429, 423])
def test_locked_is_read_from_detail_code(status_code):
    locked = _refused(status_code, "PROFILE_PASSWORD_LOCKED", "Locked for 15 minutes.")

    with pytest.raises(AuthServiceCallError) as exc:
        _service(_session(locked)).verify_profile_password("s3cret-pass")

    assert (exc.value.status_code, exc.value.code, exc.value.detail) == (
        429,
        "PROFILE_PASSWORD_LOCKED",
        "Locked for 15 minutes.",
    )


def test_incorrect_is_read_from_detail_code():
    session = _session(_refused(400, "PROFILE_PASSWORD_INCORRECT", "Wrong answer"))

    assert _service(session).verify_profile_password("wrong-pass") is False


def test_change_with_an_invalid_new_password_shows_the_auth_service_message():
    message = "Profile Password must be 6 to 72 bytes"
    session = _session(_refused(400, "PROFILE_PASSWORD_INVALID", message))

    response = _client(_service(session)).post(
        "/super-admin/settings/change-profile-password", json=CHANGE
    )

    assert response.status_code == 400
    assert response.json()["detail"] == message


def test_change_locked_is_a_429():
    session = _session(_refused(429, "PROFILE_PASSWORD_LOCKED", "Locked for 15 minutes."))

    response = _client(_service(session)).post(
        "/super-admin/settings/change-profile-password", json=CHANGE
    )

    assert response.status_code == 429
    assert response.json()["detail"]["code"] == "PROFILE_PASSWORD_LOCKED"


def test_change_when_the_auth_service_is_down():
    session = _session(requests.ConnectionError())

    response = _client(_service(session)).post(
        "/super-admin/settings/change-profile-password", json=CHANGE
    )

    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "AUTH_SERVICE_UNAVAILABLE"


def test_seeder_no_longer_writes_a_profile_password():
    assert not hasattr(DatabaseSeeder, "_seed_profile_password")
    assert not hasattr(AppSettingsService, "ensure_default_profile_password")
