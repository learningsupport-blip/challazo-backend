"""Staff and roles with challazo-auth-service, with the auth service mocked."""

from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import MagicMock

import pytest
import requests
from fastapi.testclient import TestClient

import tests.test_forgot_password as forgot
import tests.test_staff_profile as staff_profile
from app.dependencies import (
    get_access_service,
    get_firebase,
    get_user_service,
    get_verification_service,
)
from app.exceptions import BadRequestError, ConflictError, InfrastructureError, NotFoundError
from app.main import app
from app.middleware.auth_middleware import (
    get_admin_user,
    get_current_user,
    get_super_admin_user,
)
from app.models.access_model import (
    RoleCreateRequest,
    RoleUpdateRequest,
    StaffUserCreateRequest,
    StaffUserUpdateRequest,
)
from app.models.user_model import CurrentUser
from app.models.verification_model import (
    ForgotPasswordResetRequest,
    ForgotPasswordStartRequest,
    StaffProfileCompleteRequest,
    StaffProfileStartRequest,
)
from app.services.access_service import AccessService
from app.services.auth_mirror_service import AuthMirrorService
from app.services.auth_service_client import AuthServiceCallError, AuthServiceClient
from app.services.user_service import UserService
from app.utils.phone import ten_digit_mobile
from app.utils.time import IST
from tests.signup_v2_fakes import FakeFirebase

AUTH_URL = "http://auth.test"
STAFF_ID = "5b1e7c9a-2d4f-4e8a-b6c3-0f9d8e7a6b5c"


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
        return STAFF_ID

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
    monkeypatch.setenv("COOKIE_SAMESITE", "none")
    yield
    app.dependency_overrides.clear()


def _super_admin():
    return CurrentUser(user_id="super-1", email="s@x.com", name="Super", role="super_admin")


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
    session = _session(_reply(201, body={"id": STAFF_ID}))
    AuthServiceClient(session=session).create_user({"email": "a@x.com"})
    args, body, headers = _sent(session)
    assert args == ("POST", f"{AUTH_URL}/internal/users")
    assert body == {"email": "a@x.com"}
    assert headers["X-Internal-Secret"] == "test-secret"


def test_create_user_returns_the_new_id():
    reply = _reply(201, body={"id": STAFF_ID, "email": "a@x.com", "role": "admin"})
    created = AuthServiceClient(session=_session(reply)).create_user({"email": "a@x.com"})
    assert created == STAFF_ID


def test_create_user_without_an_id_in_the_answer_fails():
    client = AuthServiceClient(session=_session(_reply(201)))

    with pytest.raises(AuthServiceCallError) as exc:
        client.create_user({"email": "a@x.com"})

    assert exc.value.status_code == 502
    assert exc.value.code == "AUTH_SERVICE_SYNC_FAILED"


def test_create_user_without_url_is_a_503(monkeypatch):
    monkeypatch.setenv("AUTH_SERVICE_URL", "")
    session = MagicMock()

    with pytest.raises(AuthServiceCallError) as exc:
        AuthServiceClient(session=session).create_user({"email": "a@x.com"})

    assert exc.value.status_code == 503
    assert exc.value.code == "AUTH_SERVICE_DISABLED"
    session.request.assert_not_called()


def test_create_user_email_taken_is_a_409():
    client = AuthServiceClient(session=_session(_reply(409, "EMAIL_TAKEN")))

    with pytest.raises(AuthServiceCallError) as exc:
        client.create_user({"email": "a@x.com"})

    assert exc.value.status_code == 409
    assert exc.value.code == "EMAIL_TAKEN"
    assert exc.value.detail == "This email is already used by another account"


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


# ----- staff users -----------------------------------------------------------


class StaffFirebase(FakeFirebase):
    def update_display_name(self, user_id, name):
        return True


def _staff_service(client=None):
    firebase = StaffFirebase()
    service = AccessService(firebase=firebase, auth_service=client or RecordingClient())
    service.seed_builtin_admin_role()
    firebase.set_document(
        "roles",
        "campus-team",
        {"name": "Campus Team", "key": "campus-team", "assignable": True, "permissions": []},
    )
    return firebase, service


def _staff_request(role_id):
    return StaffUserCreateRequest(
        first_name="Sita",
        last_name="Rao",
        email="Sita@Example.com",
        password="Str0ng-Passw0rd!",
        role_id=role_id,
    )


def test_create_custom_staff_creates_auth_service_user():
    client = RecordingClient()
    firebase, service = _staff_service(client)

    service.create_staff_user(_staff_request("campus-team"), "super-1")

    assert client.calls == [
        (
            "create_user",
            {
                "email": "sita@example.com",
                "first_name": "Sita",
                "last_name": "Rao",
                "role": "custom",
                "custom_role_id": "campus-team",
                "profile_completed": False,
                "password": "Str0ng-Passw0rd!",
            },
        )
    ]
    stored = firebase.get_document("users", STAFF_ID)
    assert stored["role"] == "custom"
    assert stored["auth_source"] == "auth_service"
    assert firebase.created == []  # no Firebase Auth user


def test_create_staff_sends_exactly_what_the_auth_service_takes():
    # The body POST /internal/users accepted when called by hand (201).
    session = _session(_reply(201, body={"id": STAFF_ID}))
    firebase, service = _staff_service(AuthServiceClient(session=session))
    firebase.set_document(
        "roles",
        "test-team",
        {"name": "Test Team", "key": "test-team", "assignable": True, "permissions": []},
    )

    service.create_staff_user(
        StaffUserCreateRequest(
            first_name="Test",
            last_name="Staff",
            email="test.staff2@example.com",
            password="Test12345",
            role_id="test-team",
        ),
        "super-1",
    )

    args, body, headers = _sent(session)
    assert args == ("POST", f"{AUTH_URL}/internal/users")
    assert headers["Content-Type"] == "application/json"
    assert body == {
        "email": "test.staff2@example.com",
        "first_name": "Test",
        "last_name": "Staff",
        "role": "custom",
        "custom_role_id": "test-team",
        "profile_completed": False,
        "password": "Test12345",
    }


WEAK_PASSWORDS = [
    ("12345678", "Password must contain at least 1 letter and 1 number"),
    ("testpassword", "Password must contain at least 1 letter and 1 number"),
    ("Test1", "Password must be at least 8 characters"),
]


@pytest.mark.parametrize("password, rule", WEAK_PASSWORDS)
def test_weak_staff_password_is_refused_before_anything_is_created(password, rule):
    # The auth service refused these with 422 after Firebase already took them.
    client = RecordingClient()
    firebase, service = _staff_service(client)

    with pytest.raises(BadRequestError) as exc:
        service.create_staff_user(
            StaffUserCreateRequest(
                first_name="Test",
                last_name="Staff",
                email="test.staff2@example.com",
                password=password,
                role_id="campus-team",
            ),
            "super-1",
        )

    assert exc.value.code == "WEAK_PASSWORD"
    assert exc.value.detail == rule
    assert client.calls == []


def test_weak_staff_password_route_answers_400():
    firebase, service = _staff_service()
    app.dependency_overrides[get_super_admin_user] = _super_admin
    app.dependency_overrides[get_access_service] = lambda: service

    response = TestClient(app).post(
        "/admin/access/users",
        json={
            "first_name": "Test",
            "last_name": "Staff",
            "email": "test.staff2@example.com",
            "password": "12345678",
            "role_id": "campus-team",
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"] == {
        "code": "WEAK_PASSWORD",
        "message": "Password must contain at least 1 letter and 1 number",
    }


def test_refusal_reason_is_in_the_error_and_the_log(caplog):
    message = "password: Password must contain at least 1 letter and 1 number"
    reply = _reply(422, body={"detail": {"code": "VALIDATION_ERROR", "message": message}})
    client = AuthServiceClient(session=_session(reply))

    with caplog.at_level("WARNING"), pytest.raises(AuthServiceCallError) as exc:
        client.create_user({"legacy_uid": "u1", "password": "testpassword"})

    assert exc.value.status_code == 502
    assert exc.value.detail == (
        f"The auth service refused this change (422 VALIDATION_ERROR: {message})"
    )
    assert message in caplog.text
    assert "testpassword" not in caplog.text


def test_create_admin_sends_no_custom_role_id():
    client = RecordingClient()
    _, service = _staff_service(client)

    service.create_staff_user(_staff_request("admin"), "super-1")

    sent = client.calls[0][1]
    assert sent["role"] == "admin"
    assert "custom_role_id" not in sent


def test_failed_auth_service_create_saves_nothing():
    firebase, service = _staff_service(RecordingClient(error=_down()))

    with pytest.raises(AuthServiceCallError):
        service.create_staff_user(_staff_request("campus-team"), "super-1")

    assert firebase.get_document("users", STAFF_ID) is None
    assert firebase.query_collection("users", "email", "==", "sita@example.com") == []


def test_failed_firestore_save_removes_the_auth_service_user():
    client = RecordingClient()
    firebase, service = _staff_service(client)
    firebase.set_document = MagicMock(side_effect=RuntimeError("Firestore down"))

    with pytest.raises(RuntimeError):
        service.create_staff_user(_staff_request("admin"), "super-1")

    assert client.calls[-1] == ("delete_user", STAFF_ID)


def test_email_already_in_firestore_is_refused_before_the_auth_service():
    client = RecordingClient()
    firebase, service = _staff_service(client)
    firebase.set_document("users", "old-uid", {"email": "sita@example.com", "role": "student"})

    with pytest.raises(ConflictError) as exc:
        service.create_staff_user(_staff_request("admin"), "super-1")

    assert exc.value.code == "EMAIL_TAKEN"
    assert client.calls == []


def test_staff_update_is_pushed():
    client = RecordingClient()
    firebase, service = _staff_service(client)
    firebase.set_document("users", "staff-1", {"role": "admin", "email": "a@x.com"})

    service.update_staff_user(
        "staff-1", StaffUserUpdateRequest(first_name="Sita", last_name="Rao", role_id="campus-team")
    )

    assert client.calls == [
        (
            "try_update_user",
            "staff-1",
            {
                "first_name": "Sita",
                "last_name": "Rao",
                "role": "custom",
                "custom_role_id": "campus-team",
            },
        )
    ]


def test_super_admin_update_pushes_only_the_name():
    client = RecordingClient()
    firebase, service = _staff_service(client)
    firebase.set_document("users", "super-1", {"role": "super_admin", "email": "s@x.com"})

    service.update_staff_user("super-1", StaffUserUpdateRequest(first_name="Super", last_name="A"))

    assert client.calls == [
        ("try_update_user", "super-1", {"first_name": "Super", "last_name": "A"})
    ]


def test_staff_update_is_saved_when_the_push_fails():
    client = AuthServiceClient(session=_session(requests.ConnectionError()))
    firebase, service = _staff_service(client)
    firebase.set_document("users", "staff-1", {"role": "admin", "email": "a@x.com"})

    service.update_staff_user(
        "staff-1", StaffUserUpdateRequest(first_name="Sita", last_name="Rao", role_id="campus-team")
    )

    assert firebase.get_document("users", "staff-1")["custom_role_id"] == "campus-team"


def test_staff_delete_goes_to_auth_service_first():
    client = RecordingClient()
    firebase, service = _staff_service(client)
    firebase.set_document("users", "staff-1", {"role": "custom", "custom_role_id": "campus-team"})

    assert service.delete_staff_user("staff-1", "super-1") is True

    assert client.calls == [("delete_user", "staff-1")]
    assert firebase.get_document("users", "staff-1") is None


def test_failed_auth_service_delete_keeps_the_staff_user():
    firebase, service = _staff_service(RecordingClient(error=_down()))
    firebase.set_document("users", "staff-1", {"role": "admin"})

    with pytest.raises(AuthServiceCallError):
        service.delete_staff_user("staff-1", "super-1")

    assert firebase.get_document("users", "staff-1") is not None
    assert firebase.deleted_users == []


def test_staff_routes_return_the_auth_service_error():
    firebase, service = _staff_service(RecordingClient(error=_down()))
    firebase.set_document("users", "staff-1", {"role": "admin"})
    app.dependency_overrides[get_access_service] = lambda: service
    app.dependency_overrides[get_super_admin_user] = lambda: _super_admin()
    client = TestClient(app)

    created = client.post(
        "/admin/access/users",
        json={
            "first_name": "Sita",
            "last_name": "Rao",
            "email": "sita@example.com",
            "password": "Str0ng-Passw0rd!",
            "role_id": "campus-team",
        },
    )
    deleted = client.delete("/admin/access/users/staff-1")

    for response in (created, deleted):
        assert response.status_code == 502
        assert response.json()["detail"]["code"] == "AUTH_SERVICE_UNAVAILABLE"


# ----- evaluators and admin name change --------------------------------------


def _user_service(client=None):
    firebase = FakeFirebase()
    return firebase, UserService(firebase=firebase, auth_service=client or RecordingClient())


def test_approving_an_evaluator_is_pushed_and_can_be_repeated():
    client = RecordingClient()
    firebase, service = _user_service(client)
    firebase.set_document("users", "eval-1", {"role": "evaluator", "approval_status": "pending"})

    assert service.approve_evaluator("eval-1")["approval_status"] == "approved"
    # Approving again resends it, for when the first push failed.
    service.approve_evaluator("eval-1")

    assert client.calls == [
        ("update_user", "eval-1", {"approval_status": "approved"}),
        ("update_user", "eval-1", {"approval_status": "approved"}),
    ]


def test_failed_approval_push_keeps_the_evaluator_pending():
    # The auth service login is what lets the evaluator in, so it must agree.
    firebase, service = _user_service(AuthServiceClient(session=_session(requests.Timeout())))
    firebase.set_document("users", "eval-1", {"role": "evaluator", "approval_status": "pending"})

    with pytest.raises(AuthServiceCallError) as exc:
        service.approve_evaluator("eval-1")

    assert exc.value.status_code == 504
    assert firebase.get_document("users", "eval-1")["approval_status"] == "pending"


def test_approve_route_returns_the_auth_service_error():
    firebase, service = _user_service(RecordingClient(error=_down()))
    firebase.set_document("users", "eval-1", {"role": "evaluator", "approval_status": "pending"})
    app.dependency_overrides[get_admin_user] = _super_admin
    app.dependency_overrides[get_user_service] = lambda: service

    response = TestClient(app).post("/admin/evaluators/eval-1/approve")

    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "AUTH_SERVICE_UNAVAILABLE"
    assert firebase.get_document("users", "eval-1")["approval_status"] == "pending"


def test_admin_name_change_is_pushed_as_first_and_last_name():
    client = RecordingClient()
    firebase, service = _user_service(client)
    firebase.set_document("users", "eval-1", {"role": "evaluator", "name": "Old"})

    service.update_name("eval-1", "Sita Devi Rao")

    assert firebase.get_document("users", "eval-1")["name"] == "Sita Devi Rao"
    assert client.calls == [
        ("try_update_user", "eval-1", {"first_name": "Sita", "last_name": "Devi Rao"})
    ]


def test_evaluator_delete_goes_to_auth_service_first():
    client = RecordingClient()
    firebase, service = _user_service(client)
    firebase.set_document("users", "eval-1", {"role": "evaluator"})

    service.delete_evaluator_account("eval-1")

    assert client.calls == [("delete_user", "eval-1")]
    assert firebase.get_document("users", "eval-1") is None


def test_failed_evaluator_delete_keeps_the_evaluator():
    firebase, service = _user_service(RecordingClient(error=_down()))
    firebase.set_document("users", "eval-1", {"role": "evaluator"})
    app.dependency_overrides[get_user_service] = lambda: service
    app.dependency_overrides[get_super_admin_user] = lambda: _super_admin()

    response = TestClient(app).delete("/admin/evaluators/eval-1")

    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "AUTH_SERVICE_UNAVAILABLE"
    assert firebase.get_document("users", "eval-1") is not None
    assert firebase.deleted_users == []


def _reset_request(session_id):
    return ForgotPasswordResetRequest(
        session_id=session_id,
        email="ada@example.com",
        mobile_number="9876543210",
        new_password="Newpass1",
        confirm_password="Newpass1",
    )


def _verified_reset(client):
    service, firebase, _ = forgot._service(datetime(2026, 9, 4, 12, 0, tzinfo=IST))
    service.user_service.auth_service = client
    forgot._seed_user(firebase)
    started = service.start_password_reset(ForgotPasswordStartRequest(email="ada@example.com"))
    forgot._verify_both(service, started["session_id"])
    return service, firebase, started["session_id"]


def test_forgot_password_reset_goes_to_auth_service_first():
    client = RecordingClient()
    service, firebase, session_id = _verified_reset(client)

    service.reset_password(_reset_request(session_id))

    assert client.calls == [("set_password", "uid-ada", "Newpass1")]
    assert firebase.password_updates == [("uid-ada", "Newpass1")]


def test_failed_auth_service_reset_keeps_the_old_password():
    service, firebase, session_id = _verified_reset(RecordingClient(error=_down()))

    with pytest.raises(AuthServiceCallError):
        service.reset_password(_reset_request(session_id))

    assert firebase.password_updates == []
    # The session stays, so the user can try again.
    assert firebase.get_document("verification_sessions", session_id) is not None


def test_forgot_password_sends_an_auth_service_user_elsewhere():
    service, firebase, email = forgot._service(datetime(2026, 9, 4, 12, 0, tzinfo=IST))
    forgot._seed_user(firebase)
    firebase.update_document("users", "uid-ada", {"auth_source": "auth_service"})

    with pytest.raises(NotFoundError) as missing:
        service.start_password_reset(ForgotPasswordStartRequest(email="ada@example.com"))

    assert missing.value.code == "ACCOUNT_NOT_FOUND"
    assert email.sent_to == []


def _old_login(monkeypatch, user_doc):
    monkeypatch.setenv("FIREBASE_PROJECT_ID", "challazo-test")
    monkeypatch.setenv("FIREBASE_WEB_API_KEY", "web-key")
    firebase = MagicMock()
    firebase.get_user_by_email.return_value = MagicMock(uid="uid-ada", email="ada@example.com")
    users = MagicMock()
    users.get_user.return_value = user_doc
    app.dependency_overrides[get_firebase] = lambda: firebase
    app.dependency_overrides[get_user_service] = lambda: users
    app.dependency_overrides[get_access_service] = lambda: MagicMock()
    response = TestClient(app).post(
        "/auth/login", json={"email": "ada@example.com", "password": "Secret12"}
    )
    return response, firebase


def test_old_login_sends_an_auth_service_user_elsewhere(monkeypatch):
    response, firebase = _old_login(
        monkeypatch, {"id": "uid-ada", "role": "student", "auth_source": "auth_service"}
    )

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "ACCOUNT_NOT_FOUND"
    firebase.sign_in_get_id_token.assert_not_called()


def test_old_login_still_signs_in_a_firebase_user(monkeypatch):
    _, firebase = _old_login(monkeypatch, {"id": "uid-ada", "role": "student"})

    firebase.sign_in_get_id_token.assert_called_once_with("ada@example.com", "Secret12")


def _change_password_client(auth_client, monkeypatch):
    monkeypatch.setenv("REQUIRE_CURRENT_PASSWORD_ON_CHANGE", "false")
    firebase = MagicMock()
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        user_id="staff-1", email="a@x.com", name="A", role="admin"
    )
    app.dependency_overrides[get_firebase] = lambda: firebase
    app.dependency_overrides[get_user_service] = lambda: UserService(
        firebase=FakeFirebase(), auth_service=auth_client
    )
    return TestClient(app), firebase


def test_change_password_goes_to_auth_service_first(monkeypatch):
    client = RecordingClient()
    http, firebase = _change_password_client(client, monkeypatch)

    response = http.post(
        "/auth/change-password",
        json={"new_password": "Newpass1", "confirm_new_password": "Newpass1"},
    )

    assert response.status_code == 200
    assert client.calls == [("set_password", "staff-1", "Newpass1")]
    firebase.update_user_password.assert_called_once_with("staff-1", "Newpass1")


def test_failed_auth_service_password_change_changes_nothing(monkeypatch):
    http, firebase = _change_password_client(RecordingClient(error=_down()), monkeypatch)

    response = http.post(
        "/auth/change-password",
        json={"new_password": "Newpass1", "confirm_new_password": "Newpass1"},
    )

    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "AUTH_SERVICE_UNAVAILABLE"
    firebase.update_user_password.assert_not_called()


@pytest.mark.parametrize("password, rule", WEAK_PASSWORDS)
def test_weak_password_change_is_refused_before_anything_changes(monkeypatch, password, rule):
    client = RecordingClient()
    http, firebase = _change_password_client(client, monkeypatch)

    response = http.post(
        "/auth/change-password",
        json={"new_password": password, "confirm_new_password": password},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == {"code": "WEAK_PASSWORD", "message": rule}
    assert client.calls == []
    firebase.update_user_password.assert_not_called()


@pytest.mark.parametrize("password, rule", WEAK_PASSWORDS)
def test_weak_forgot_password_reset_is_refused_before_anything_changes(password, rule):
    client = RecordingClient()
    service, firebase, session_id = _verified_reset(client)
    request = _reset_request(session_id)
    request.new_password = password
    request.confirm_password = password

    with pytest.raises(BadRequestError) as exc:
        service.reset_password(request)

    assert exc.value.code == "WEAK_PASSWORD"
    assert exc.value.detail == rule
    assert client.calls == []
    assert firebase.password_updates == []
    assert firebase.get_document("verification_sessions", session_id) is not None


# ----- mirror ----------------------------------------------------------------


def _remote_staff(**overrides):
    """GET /internal/users/{id} for a staff user, as the auth service answers it."""
    user = {
        "id": "0b6f8c6e-0000-4000-8000-000000000009",
        "legacy_uid": None,
        "first_name": "Sita",
        "last_name": "Rao",
        "name": "Sita Rao",
        "email": "Sita@Example.com",
        "role": "custom",
        "custom_role_id": "campus-team",
        "employee_id": "NW0001",
        "mobile_no": "9876543210",
        "mobile_number": "9876543210",
        "approval_status": None,
        "profile_completed": True,
        "email_verified": True,
        "phone_verified": True,
        "is_active": True,
    }
    user.update(overrides)
    return user


def _mirror(firebase=None):
    firebase = firebase or FakeFirebase()
    return firebase, AuthMirrorService(firebase=firebase, client=RecordingClient())


def test_mirror_creates_a_staff_doc_like_a_challazo_staff_user():
    firebase, mirror = _mirror()

    mirror.save(_remote_staff(), user_id="auth-1")

    doc = firebase.get_document("users", "auth-1")
    assert doc["role"] == "custom"
    assert doc["custom_role_id"] == "campus-team"
    assert doc["email"] == "sita@example.com"
    assert doc["employee_id"] == "NW0001"
    assert doc["mobile_no"] == "+919876543210"
    assert doc["profile_completed"] is True
    assert doc["phone_verified"] is True
    assert doc["auth_source"] == "auth_service"
    assert "approval_status" not in doc


def test_mirror_staff_role_details():
    firebase, mirror = _mirror()

    mirror.save(_remote_staff(role="admin", custom_role_id=None), user_id="admin-1")
    mirror.save(_remote_staff(role="evaluator", email="e@x.com"), user_id="eval-1")
    mirror.save(_remote_staff(role="super_admin", email="s@x.com"), user_id="super-1")

    assert firebase.get_document("users", "admin-1")["custom_role_id"] is None
    # An evaluator the auth service sent without a status waits for approval.
    assert firebase.get_document("users", "eval-1")["approval_status"] == "pending"
    assert firebase.get_document("users", "super-1")["role"] == "super_admin"


def test_mirror_never_overwrites_staff_fields():
    firebase, mirror = _mirror()
    firebase.set_document(
        "users",
        "auth-1",
        {
            "role": "admin",
            "custom_role_id": None,
            "profile_completed": False,
            "employee_id": "OLD",
            "auth_source": "auth_service",
        },
    )

    saved = mirror.save(_remote_staff(), user_id="auth-1")

    doc = firebase.get_document("users", "auth-1")
    assert (doc["role"], doc["custom_role_id"]) == ("admin", None)
    assert doc["profile_completed"] is False
    assert doc["employee_id"] == "OLD"
    assert doc["auth_synced_at"]
    assert saved["role"] == "admin"


def test_mirror_returns_a_firebase_staff_doc_untouched():
    firebase, mirror = _mirror()
    firebase.set_document("users", "fb-1", {"role": "admin", "email": "a@x.com"})

    assert mirror.save(_remote_staff(), user_id="fb-1") == {"role": "admin", "email": "a@x.com"}
    assert firebase.get_document("users", "fb-1") == {"role": "admin", "email": "a@x.com"}


def test_staff_doc_is_not_stale_over_role_or_profile():
    doc = {"role": "custom", "custom_role_id": "campus-team", "profile_completed": False}
    claims = {"role": "admin", "profile_completed": True, "iat": 10}
    assert AuthMirrorService._is_stale(doc, claims) is False
    # A student's doc still follows the token.
    student = {"role": "student", "profile_completed": False}
    assert AuthMirrorService._is_stale(student, {"role": "student", "profile_completed": True})


def test_new_staff_doc_with_a_firebase_accounts_email_is_refused():
    firebase, mirror = _mirror()
    firebase.set_document("users", "fb-1", {"role": "admin", "email": "sita@example.com"})

    with pytest.raises(ConflictError) as exc:
        mirror.save(_remote_staff(), user_id="auth-1")

    assert exc.value.code == "AUTH_SERVICE_NOT_LINKED"
    assert firebase.get_document("users", "auth-1") is None


def _sync_roles_client(session):
    firebase = FakeFirebase()
    service = AccessService(firebase=firebase, auth_service=AuthServiceClient(session=session))
    service.seed_builtin_admin_role()
    firebase.set_document(
        "roles",
        "campus-team",
        {"name": "Campus Team", "permissions": ["overview"], "assignable": True},
    )
    app.dependency_overrides[get_access_service] = lambda: service
    app.dependency_overrides[get_super_admin_user] = lambda: _super_admin()
    return TestClient(app)


def test_sync_roles_sends_custom_roles():
    result = {"total": 1, "created": 1, "updated": 0, "skipped": 0, "problems": []}
    session = _session(_reply(200, body=result))

    response = _sync_roles_client(session).post("/admin/auth-service/sync-roles")

    assert response.status_code == 200
    assert response.json() == {"message": "Roles sent to the auth service", **result}
    _, body, _ = _sent(session)
    assert body == {
        "roles": [{"id": "campus-team", "name": "Campus Team", "permissions": ["overview"]}]
    }


def test_sync_roles_errors(monkeypatch):
    client = _sync_roles_client(_session(_reply(500)))
    response = client.post("/admin/auth-service/sync-roles")
    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "AUTH_SERVICE_SYNC_FAILED"

    monkeypatch.setenv("AUTH_SERVICE_URL", "")
    response = client.post("/admin/auth-service/sync-roles")
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "AUTH_SERVICE_NOT_CONFIGURED"


def _verified_staff_profile(client):
    service, firebase = staff_profile._service()
    service.user_service.auth_service = client
    session_id = service.start_staff_profile(
        "staff-1",
        StaffProfileStartRequest(email="ada@challazo.com"),
    )
    firebase.update_document("verification_sessions", session_id, {"email_verified": True})
    request = StaffProfileCompleteRequest(
        session_id=session_id,
        email="ada@challazo.com",
        mobile_number="+919876543210",
        employee_id="EMP-1",
    )
    return service, firebase, request


def test_staff_profile_complete_is_sent_to_auth_service_first():
    client = RecordingClient()
    service, firebase, request = _verified_staff_profile(client)

    service.complete_staff_profile("staff-1", request)

    assert client.calls == [
        (
            "update_user",
            "staff-1",
            {
                "profile_completed": True,
                "employee_id": "EMP-1",
                "mobile_number": "9876543210",
                "email_verified": True,
                "phone_verified": False,
            },
        )
    ]
    assert firebase.get_document("users", "staff-1")["profile_completed"] is True


def test_failed_auth_service_profile_keeps_the_profile_open():
    service, firebase, request = _verified_staff_profile(RecordingClient(error=_down()))

    with pytest.raises(AuthServiceCallError):
        service.complete_staff_profile("staff-1", request)

    assert firebase.get_document("users", "staff-1")["profile_completed"] is False
    assert firebase.get_document("verification_sessions", request.session_id) is not None


TAKEN = [
    ("PHONE_TAKEN", "This mobile number is already used by another account"),
    ("EMPLOYEE_ID_TAKEN", "This employee ID is already used by another account"),
]


@pytest.mark.parametrize("code, message", TAKEN)
def test_taken_in_the_auth_service_is_a_409(code, message):
    client = AuthServiceClient(session=_session(_reply(409, code)))

    with pytest.raises(AuthServiceCallError) as exc:
        client.update_user("staff-1", {"mobile_number": "9876543210"})

    assert exc.value.status_code == 409
    assert exc.value.code == code
    assert exc.value.detail == message


@pytest.mark.parametrize("code, message", TAKEN)
def test_taken_in_the_auth_service_saves_nothing(code, message):
    session = _session(_reply(409, code))
    service, firebase, request = _verified_staff_profile(AuthServiceClient(session=session))

    with pytest.raises(AuthServiceCallError) as exc:
        service.complete_staff_profile("staff-1", request)

    assert exc.value.code == code
    user = firebase.get_document("users", "staff-1")
    assert user["profile_completed"] is False
    assert not user.get("employee_id")
    assert firebase.get_document("verification_sessions", request.session_id) is not None
    # The auth service was asked once, and before anything was written.
    assert session.request.call_count == 1


def test_profile_route_answers_409_phone_taken():
    session = _session(_reply(409, "PHONE_TAKEN"))
    service, _, request = _verified_staff_profile(AuthServiceClient(session=session))
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        user_id="staff-1", email="ada@challazo.com", name="Ada", role="admin"
    )
    app.dependency_overrides[get_verification_service] = lambda: service

    response = TestClient(app).post("/auth/profile/complete", json=request.model_dump())

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "PHONE_TAKEN",
        "message": "This mobile number is already used by another account",
    }


def test_ten_digit_mobile():
    assert ten_digit_mobile("+919876543210") == "9876543210"
    assert ten_digit_mobile("98765 43210") == "9876543210"
    assert ten_digit_mobile(None) == ""


def test_evaluator_delete_without_url_deletes_nothing(monkeypatch):
    monkeypatch.setenv("AUTH_SERVICE_URL", "")
    session = MagicMock()
    firebase, service = _user_service(AuthServiceClient(session=session))
    firebase.set_document("users", "eval-1", {"role": "evaluator"})

    with pytest.raises(AuthServiceCallError) as exc:
        service.delete_evaluator_account("eval-1")

    assert exc.value.code == "AUTH_SERVICE_DISABLED"
    session.request.assert_not_called()
    assert firebase.get_document("users", "eval-1") is not None


def test_staff_delete_no_longer_touches_firebase_auth():
    client = RecordingClient()
    firebase, service = _staff_service(client)
    firebase.set_document("users", "staff-1", {"role": "custom", "email": "s@x.com"})
    firebase.delete_user = MagicMock()

    assert service.delete_staff_user("staff-1", "super-1") is True

    assert client.calls == [("delete_user", "staff-1")]
    firebase.delete_user.assert_not_called()
    assert firebase.get_document("users", "staff-1") is None
