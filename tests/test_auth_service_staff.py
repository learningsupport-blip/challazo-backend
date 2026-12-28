"""Staff and roles with challazo-auth-service, with the auth service mocked."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
import requests

from app.exceptions import InfrastructureError
from app.models.access_model import RoleCreateRequest, RoleUpdateRequest
from app.services.access_service import AccessService
from app.services.auth_service_client import AuthServiceCallError, AuthServiceClient
from tests.signup_v2_fakes import FakeFirebase

AUTH_URL = "http://auth.test"


class RecordingClient(AuthServiceClient):
    """Records what would be sent. ``error`` makes the required calls fail."""

    def __init__(self, error: Exception | None = None):
        super().__init__(session=MagicMock())
        self.calls: list[tuple] = []
        self.error = error

    def _fail(self):
        if self.error:
            raise self.error

    def create_user(self, user):
        self.calls.append(("create_user", user))
        self._fail()

    def update_user(self, user_id, fields):
        self.calls.append(("update_user", user_id, fields))
        self._fail()

    def try_update_user(self, user_id, fields):
        self.calls.append(("try_update_user", user_id, fields))

    def set_password(self, user_id, password):
        self.calls.append(("set_password", user_id, password))
        self._fail()

    def delete_user(self, user_id):
        self.calls.append(("delete_user", user_id))
        self._fail()

    def push_role(self, role_id, name, permissions):
        self.calls.append(("push_role", role_id, name, permissions))

    def rename_role(self, role_id, new_id, name):
        self.calls.append(("rename_role", role_id, new_id, name))

    def remove_role(self, role_id):
        self.calls.append(("remove_role", role_id))


def _down():
    return AuthServiceCallError("down", code="AUTH_SERVICE_UNAVAILABLE", status_code=502)


@pytest.fixture(autouse=True)
def _auth_env(monkeypatch):
    monkeypatch.setenv("AUTH_SERVICE_URL", AUTH_URL)
    monkeypatch.setenv("AUTH_SERVICE_INTERNAL_SECRET", "test-secret")
    monkeypatch.delenv("AUTH_SERVICE_ISSUER", raising=False)


def _reply(status_code, code=None, body=None):
    response = MagicMock(status_code=status_code)
    if code:
        response.json.return_value = {"detail": {"code": code, "message": "x"}}
    elif body is not None:
        response.json.return_value = body
    else:
        response.json.side_effect = ValueError("no json")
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


# ----- client ----------------------------------------------------------------


def test_create_user_posts_with_secret():
    session = _session(_reply(201))
    AuthServiceClient(session=session).create_user({"legacy_uid": "u1", "email": "a@x.com"})
    args, body, headers = _sent(session)
    assert args == ("POST", f"{AUTH_URL}/internal/users")
    assert body == {"legacy_uid": "u1", "email": "a@x.com"}
    assert headers["X-Internal-Secret"] == "test-secret"


def test_update_user_patches_and_skips_unknown_user():
    session = _session(_reply(200))
    client = AuthServiceClient(session=session)
    client.update_user("u1", {"first_name": "Sita"})
    args, body, _ = _sent(session)
    assert args == ("PATCH", f"{AUTH_URL}/internal/users/u1")
    assert body == {"first_name": "Sita"}

    session.request.return_value = _reply(404, "USER_NOT_FOUND")
    client.update_user("u1", {"first_name": "Sita"})


def test_set_password_puts_and_skips_unknown_user():
    session = _session(_reply(204))
    client = AuthServiceClient(session=session)
    client.set_password("u1", "N3w-Passw0rd!")
    args, body, _ = _sent(session)
    assert args == ("PUT", f"{AUTH_URL}/internal/users/u1/password")
    assert body == {"password": "N3w-Passw0rd!"}

    session.request.return_value = _reply(404, "USER_NOT_FOUND")
    client.set_password("u1", "N3w-Passw0rd!")


@pytest.mark.parametrize(
    "reply, status_code, code",
    [
        (_reply(400, "PROFILE_NOT_REQUIRED"), 502, "AUTH_SERVICE_SYNC_FAILED"),
        (_reply(404, "NOT_FOUND"), 502, "AUTH_SERVICE_SYNC_FAILED"),
        (_reply(500), 502, "AUTH_SERVICE_SYNC_FAILED"),
        (requests.Timeout(), 504, "AUTH_SERVICE_TIMEOUT"),
        (requests.ConnectionError(), 502, "AUTH_SERVICE_UNAVAILABLE"),
    ],
)
def test_required_calls_raise(reply, status_code, code):
    client = AuthServiceClient(session=_session(reply))
    for call in (
        lambda: client.create_user({"legacy_uid": "u1"}),
        lambda: client.update_user("u1", {"first_name": "Sita"}),
        lambda: client.set_password("u1", "N3w-Passw0rd!"),
    ):
        with pytest.raises(AuthServiceCallError) as exc:
            call()
        assert exc.value.status_code == status_code
        assert exc.value.code == code


def test_password_is_not_in_the_error():
    client = AuthServiceClient(session=_session(_reply(400, "VALIDATION_FAILED")))
    with pytest.raises(AuthServiceCallError) as exc:
        client.set_password("u1", "N3w-Passw0rd!")
    assert "N3w-Passw0rd!" not in str(exc.value)


def test_try_update_user_only_logs():
    AuthServiceClient(session=_session(requests.ConnectionError())).try_update_user(
        "u1", {"approval_status": "approved"}
    )


def test_role_calls_send_the_right_requests():
    session = _session(_reply(200))
    client = AuthServiceClient(session=session)

    client.push_role("campus-team", "Campus Team", ["overview"])
    args, body, _ = _sent(session)
    assert args == ("PUT", f"{AUTH_URL}/internal/roles/campus-team")
    assert body == {"name": "Campus Team", "permissions": ["overview"]}

    client.rename_role("campus-team", "campus-crew", "Campus Crew")
    args, body, _ = _sent(session)
    assert args == ("POST", f"{AUTH_URL}/internal/roles/campus-team/rename")
    assert body == {"new_id": "campus-crew", "name": "Campus Crew"}

    client.remove_role("campus-crew")
    args, body, _ = _sent(session)
    assert args == ("DELETE", f"{AUTH_URL}/internal/roles/campus-crew")
    assert body is None


def test_role_pushes_never_raise():
    for reply in (requests.Timeout(), _reply(409, "ROLE_IN_USE"), _reply(500)):
        client = AuthServiceClient(session=_session(reply))
        client.push_role("r", "R", [])
        client.rename_role("r", "s", "S")
        client.remove_role("r")


def test_sync_roles_posts_list_and_raises_on_failure():
    result = {"total": 1, "created": 1, "updated": 0, "skipped": 0, "problems": []}
    session = _session(_reply(200, body=result))
    client = AuthServiceClient(session=session)
    roles = [{"id": "campus-team", "name": "Campus Team", "permissions": ["overview"]}]
    assert client.sync_roles(roles) == result
    args, body, _ = _sent(session)
    assert args == ("POST", f"{AUTH_URL}/internal/roles/sync")
    assert body == {"roles": roles}

    session.request.return_value = _reply(500)
    with pytest.raises(InfrastructureError):
        client.sync_roles(roles)


def test_nothing_is_sent_without_url(monkeypatch):
    monkeypatch.setenv("AUTH_SERVICE_URL", "")
    session = MagicMock()
    client = AuthServiceClient(session=session)
    client.create_user({"legacy_uid": "u1"})
    client.update_user("u1", {"first_name": "Sita"})
    client.set_password("u1", "N3w-Passw0rd!")
    client.push_role("r", "R", [])
    client.rename_role("r", "s", "S")
    client.remove_role("r")
    session.request.assert_not_called()


# ----- roles -----------------------------------------------------------------


def test_role_create_update_rename_delete_are_pushed():
    firebase = FakeFirebase()
    client = RecordingClient()
    service = AccessService(firebase=firebase, auth_service=client)

    service.create_role(RoleCreateRequest(name="Campus Team", permissions=["overview"]), "super-1")
    service.update_role("campus-team", RoleUpdateRequest(permissions=["overview", "themes"]))
    service.update_role("campus-team", RoleUpdateRequest(name="Campus Crew"))
    service.delete_role("campus-crew")

    assert client.calls == [
        ("push_role", "campus-team", "Campus Team", ["overview"]),
        ("push_role", "campus-team", "Campus Team", ["overview", "themes"]),
        ("rename_role", "campus-team", "campus-crew", "Campus Crew"),
        ("push_role", "campus-crew", "Campus Crew", ["overview", "themes"]),
        ("remove_role", "campus-crew"),
    ]
    assert firebase.get_document("roles", "campus-crew") is None


def test_role_is_saved_even_when_the_push_fails():
    firebase = FakeFirebase()
    client = AuthServiceClient(session=_session(requests.ConnectionError()))
    service = AccessService(firebase=firebase, auth_service=client)

    service.create_role(RoleCreateRequest(name="Campus Team", permissions=["overview"]), "super-1")

    assert firebase.get_document("roles", "campus-team")["permissions"] == ["overview"]


def test_roles_for_sync_leaves_out_built_in_roles():
    firebase = FakeFirebase()
    service = AccessService(firebase=firebase, auth_service=RecordingClient())
    service.seed_builtin_admin_role()
    service.create_role(RoleCreateRequest(name="Campus Team", permissions=["overview"]), "super-1")

    assert service.roles_for_sync() == [
        {"id": "campus-team", "name": "Campus Team", "permissions": ["overview"]}
    ]
