"""challazo-auth-service integration, with the auth service mocked."""

from __future__ import annotations

import json
import time
from http.cookies import SimpleCookie
from unittest.mock import MagicMock, patch

import jwt
import pytest
import requests
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.dependencies import (
    get_app_settings_service,
    get_product_service,
    get_university_service,
    get_user_service,
)
from app.exceptions import AppError, InfrastructureError
from app.main import app
from app.middleware import auth_middleware
from app.middleware.auth_middleware import get_super_admin_user
from app.models.product_model import ProductCreateRequest, ProductUpdateRequest
from app.models.university_model import BatchCreateRequest, UniversityCreateRequest
from app.models.user_model import CurrentUser
from app.routes import auth_v2
from app.services.app_settings_service import AppSettingsService
from app.services.auth_mirror_service import AuthMirrorService, plain_id
from app.services.auth_service_client import (
    AuthServiceCallError,
    AuthServiceClient,
    ForwardedResponse,
)
from app.services.auth_service_tokens import (
    MIN_REFRESH_SECONDS,
    AuthServiceTokenError,
    AuthServiceTokenVerifier,
)
from app.services.product_service import ProductService
from app.services.university_service import UniversityService
from app.services.user_service import UserService
from app.utils.phone import stored_mobile
from tests.signup_v2_fakes import FakeFirebase

AUTH_URL = "http://auth.test"
ISSUER = "challazo-auth-service"
STUDENT_ID = "6f1c2a8e-0000-4000-8000-000000000001"
# The auth service sends hyphenated UUIDs; Challazo stores them without hyphens.
PRODUCT_UUID = "faaea390-0f34-5ac6-8034-8e0941f6ba3e"
UNIVERSITY_UUID = "1b9d6bcd-bbfd-4b2d-9b5d-ab8dfbbd4bed"
BATCH_UUID = "9c5b94b1-35ad-49bb-b118-8e8fc24abf80"
PRODUCT_ID = "faaea3900f345ac680348e0941f6ba3e"
UNIVERSITY_ID = "1b9d6bcdbbfd4b2d9b5dab8dfbbd4bed"
BATCH_ID = "9c5b94b135ad49bbb1188e8fc24abf80"


@pytest.fixture(autouse=True)
def _auth_env(monkeypatch):
    monkeypatch.setenv("AUTH_SERVICE_URL", AUTH_URL)
    monkeypatch.setenv("AUTH_SERVICE_INTERNAL_SECRET", "test-secret")
    monkeypatch.delenv("AUTH_SERVICE_ISSUER", raising=False)
    monkeypatch.setenv("COOKIE_SAMESITE", "none")
    yield
    app.dependency_overrides.clear()


# ----- helpers ---------------------------------------------------------------


def _rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwk(private_key, kid):
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    return {**jwk, "kid": kid, "use": "sig", "alg": "RS256"}


def _token(private_key, kid="k1", **overrides):
    now = int(time.time())
    claims = {
        "sub": STUDENT_ID,
        "role": "student",
        "product_id": PRODUCT_UUID,
        "product_category": "NIAT",
        "university_id": UNIVERSITY_UUID,
        "batch_id": BATCH_UUID,
        "profile_completed": True,
        "iss": ISSUER,
        "iat": now,
        "exp": now + 900,
        "jti": "jti-1",
    }
    claims.update(overrides)
    return jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": kid})


def _remote_user(**overrides):
    user = {
        "id": STUDENT_ID,
        "first_name": "Asha",
        "last_name": "Rao",
        "name": "Asha Rao",
        "email": "Asha@Example.com",
        "role": "student",
        "niat_id": "N123",
        "mobile_no": "+919876543210",
        "university_id": UNIVERSITY_UUID,
        "batch_id": BATCH_UUID,
        "product_id": PRODUCT_UUID,
        "product_category": "NIAT",
        "approval_status": "approved",
        "profile_completed": True,
        "is_active": True,
    }
    user.update(overrides)
    return user


class FakeAuthClient(AuthServiceClient):
    """Records calls instead of going over HTTP."""

    def __init__(self, jwks=None, users=None):
        super().__init__(session=MagicMock())
        self.jwks = jwks or {"keys": []}
        self.users = users or {}
        self.jwks_calls = 0
        self.user_calls: list[str] = []
        self.forwarded: list[dict] = []
        self.reply = ForwardedResponse(status_code=200, body=b"{}", content_type="application/json")
        self.pushed: list[tuple[str, dict]] = []
        self.removed: list[tuple[str, str]] = []
        self.synced: list[dict] = []
        self.deleted: list[str] = []
        self.delete_error: Exception | None = None

    def fetch_jwks(self):
        self.jwks_calls += 1
        return self.jwks

    def fetch_user(self, user_id):
        self.user_calls.append(user_id)
        return self.users.get(user_id)

    def forward(self, method, path, *, params=None, body=None, headers=None):
        self.forwarded.append(
            {"method": method, "path": path, "params": params, "body": body, "headers": headers}
        )
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def push_catalog_item(self, kind, item):
        self.pushed.append((kind, item))

    def remove_catalog_item(self, kind, item_id):
        self.removed.append((kind, item_id))

    def sync_catalog(self, catalog):
        self.synced.append(catalog)
        return {}

    def delete_user(self, user_id):
        self.deleted.append(user_id)
        if self.delete_error:
            raise self.delete_error


def _set_cookies(response) -> dict[str, SimpleCookie]:
    cookies = {}
    for header in response.headers.get_list("set-cookie"):
        parsed: SimpleCookie = SimpleCookie()
        parsed.load(header)
        for name, morsel in parsed.items():
            cookies[name] = morsel
    return cookies


# ----- switch ----------------------------------------------------------------


def test_switch_is_off_by_default():
    service = AppSettingsService(firebase=FakeFirebase())
    setting = service.get_auth_service_setting()
    assert setting["use_auth_service"] is False
    assert setting["auth_service_configured"] is True
    assert service.use_auth_service() is False


def test_switch_cannot_turn_on_without_url(monkeypatch):
    monkeypatch.setenv("AUTH_SERVICE_URL", "")
    service = AppSettingsService(firebase=FakeFirebase())
    with pytest.raises(AppError) as exc:
        service.set_auth_service_setting(True, "super-1")
    assert exc.value.code == "AUTH_SERVICE_NOT_CONFIGURED"
    # Turning it off is always allowed.
    assert service.set_auth_service_setting(False, "super-1")["use_auth_service"] is False


def test_switch_on_and_public_auth_mode(monkeypatch):
    service = AppSettingsService(firebase=FakeFirebase())
    saved = service.set_auth_service_setting(True, "super-1")
    assert saved["use_auth_service"] is True
    assert saved["updated_by"] == "super-1"

    app.dependency_overrides[get_app_settings_service] = lambda: service
    client = TestClient(app)
    assert client.get("/auth-mode").json() == {"use_auth_service": True}

    # The URL going away turns the frontend back to the old login.
    monkeypatch.setenv("AUTH_SERVICE_URL", "")
    assert client.get("/auth-mode").json() == {"use_auth_service": False}


def test_super_admin_settings_route_refuses_without_url(monkeypatch):
    monkeypatch.setenv("AUTH_SERVICE_URL", "")
    service = AppSettingsService(firebase=FakeFirebase())
    app.dependency_overrides[get_app_settings_service] = lambda: service
    app.dependency_overrides[get_super_admin_user] = lambda: CurrentUser(
        user_id="super-1", email="s@x.com", name="Super", role="super_admin"
    )
    client = TestClient(app)
    response = client.put("/super-admin/settings/auth-service", json={"use_auth_service": True})
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "AUTH_SERVICE_NOT_CONFIGURED"
    assert client.get("/super-admin/settings/auth-service").json()["use_auth_service"] is False


# ----- forwarding ------------------------------------------------------------


def _proxy_client(fake: FakeAuthClient, mirror=None) -> TestClient:
    app.dependency_overrides[auth_v2.get_auth_service_client] = lambda: fake
    app.dependency_overrides[auth_v2.get_auth_mirror] = lambda: mirror or MagicMock()
    return TestClient(app)


def test_forward_returns_503_without_url(monkeypatch):
    monkeypatch.setenv("AUTH_SERVICE_URL", "")
    fake = FakeAuthClient()
    response = _proxy_client(fake).post("/auth-v2/login", json={})
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "AUTH_SERVICE_DISABLED"
    assert fake.forwarded == []


def test_forward_login_sets_session_and_rewrites_refresh_cookie():
    access_token = _token(_rsa_key())
    fake = FakeAuthClient()
    fake.reply = ForwardedResponse(
        status_code=200,
        body=json.dumps(
            {
                "user_id": STUDENT_ID,
                "role": "student",
                "access_token": access_token,
                "token_type": "Bearer",
                "expires_in": 900,
            }
        ).encode(),
        content_type="application/json",
        set_cookies=[
            "refresh_token=opaque-refresh; Path=/auth; Max-Age=604800; "
            "Expires=Wed, 24 Dec 2026 10:00:00 GMT; Secure; HttpOnly; SameSite=Lax"
        ],
    )
    mirror = MagicMock()
    client = _proxy_client(fake, mirror)
    client.cookies.set("refresh_token", "old-refresh")

    response = client.post(
        "/auth-v2/login?next=home",
        json={"email": "a@b.com", "password": "secret12"},
        headers={"Authorization": "Bearer abc"},
    )

    assert response.status_code == 200
    sent = fake.forwarded[0]
    assert sent["method"] == "POST"
    assert sent["path"] == "/auth/login"
    assert sent["params"] == [("next", "home")]
    assert b'"email"' in sent["body"]
    assert sent["headers"]["Authorization"] == "Bearer abc"
    assert sent["headers"]["Cookie"] == "refresh_token=old-refresh"

    body = response.json()
    assert body["access_token"] == access_token
    assert body["csrf_token"]

    cookies = _set_cookies(response)
    assert cookies["refresh_token"].value == "opaque-refresh"
    # Root path: the deployed SPA calls /api/auth-v2/refresh through a rewrite.
    assert cookies["refresh_token"]["path"] == "/"
    assert cookies["refresh_token"]["max-age"] == "604800"
    assert cookies["refresh_token"]["httponly"]
    assert cookies["refresh_token"]["secure"]
    assert cookies["refresh_token"]["samesite"].lower() == "none"
    assert not cookies["refresh_token"]["domain"]
    assert cookies["access_token"].value == access_token
    assert cookies["access_token"]["path"] == "/"
    assert cookies["csrf_token"].value == body["csrf_token"]

    mirror.sync_user.assert_called_once_with(STUDENT_ID, user_id=STUDENT_ID)


def test_forward_error_passes_through_untouched():
    fake = FakeAuthClient()
    fake.reply = ForwardedResponse(
        status_code=401,
        body=b'{"code":"INVALID_CREDENTIALS","message":"Invalid email or password"}',
        content_type="application/json",
    )
    response = _proxy_client(fake).post("/auth-v2/login", json={})
    assert response.status_code == 401
    assert response.json() == {
        "code": "INVALID_CREDENTIALS",
        "message": "Invalid email or password",
    }
    assert "access_token" not in _set_cookies(response)


def test_forward_refresh_updates_session_cookie_without_mirroring():
    access_token = _token(_rsa_key())
    fake = FakeAuthClient()
    fake.reply = ForwardedResponse(
        status_code=200,
        body=json.dumps({"access_token": access_token, "expires_in": 900}).encode(),
        content_type="application/json",
    )
    mirror = MagicMock()
    response = _proxy_client(fake, mirror).post("/auth-v2/refresh")
    assert _set_cookies(response)["access_token"].value == access_token
    mirror.sync_user.assert_not_called()
    mirror.save.assert_not_called()


def test_forward_profile_complete_mirrors_returned_user():
    fake = FakeAuthClient()
    fake.reply = ForwardedResponse(
        status_code=200,
        body=json.dumps(
            {"user": {"id": STUDENT_ID, "role": "student"}, "access_token": _token(_rsa_key())}
        ).encode(),
        content_type="application/json",
    )
    mirror = MagicMock()
    _proxy_client(fake, mirror).post("/auth-v2/student-profile/complete", json={})
    mirror.save.assert_called_once_with(
        {"id": STUDENT_ID, "role": "student"}, user_id=STUDENT_ID
    )


def test_mirror_failure_does_not_fail_login():
    fake = FakeAuthClient()
    fake.reply = ForwardedResponse(
        status_code=200,
        body=json.dumps({"access_token": _token(_rsa_key())}).encode(),
        content_type="application/json",
    )
    mirror = MagicMock()
    mirror.sync_user.side_effect = RuntimeError("firestore down")
    response = _proxy_client(fake, mirror).post("/auth-v2/login", json={})
    assert response.status_code == 200


STAFF_ID = "0b6f8c6e-0000-4000-8000-000000000009"


@pytest.mark.parametrize("role", ["super_admin", "admin", "custom", "evaluator"])
@pytest.mark.parametrize("path", ["login", "register/complete", "refresh"])
def test_staff_token_gets_a_session(path, role):
    access_token = _token(_rsa_key(), sub=STAFF_ID, role=role)
    fake = FakeAuthClient()
    fake.reply = ForwardedResponse(
        status_code=200,
        body=json.dumps({"user_id": STAFF_ID, "role": role, "access_token": access_token}).encode(),
        content_type="application/json",
        set_cookies=["refresh_token=staff-refresh; Path=/auth; Max-Age=604800; HttpOnly"],
    )
    mirror = MagicMock()

    response = _proxy_client(fake, mirror).post(f"/auth-v2/{path}", json={})

    assert response.status_code == 200
    assert response.json()["access_token"] == access_token
    cookies = _set_cookies(response)
    assert cookies["access_token"].value == access_token
    assert cookies["refresh_token"].value == "staff-refresh"
    # Only the request is forwarded: no logout of the new session.
    assert [call["path"] for call in fake.forwarded] == [f"/auth/{path}"]
    if path == "refresh":
        mirror.sync_user.assert_not_called()
    else:
        mirror.sync_user.assert_called_once_with(STAFF_ID, user_id=STAFF_ID)


def test_pending_evaluator_login_is_refused_by_the_auth_service():
    fake = FakeAuthClient()
    fake.reply = ForwardedResponse(
        status_code=403,
        body=b'{"detail":{"code":"EVALUATOR_PENDING","message":"Pending admin approval"}}',
        content_type="application/json",
    )
    mirror = MagicMock()

    response = _proxy_client(fake, mirror).post("/auth-v2/login", json={})

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "EVALUATOR_PENDING"
    assert "access_token" not in _set_cookies(response)
    mirror.sync_user.assert_not_called()


EVALUATOR_ID = "7d3f1c2e-0b4a-4c1d-9e8f-123456789abc"


def _evaluator_signup_reply():
    return ForwardedResponse(
        status_code=200,
        body=json.dumps(
            {
                "user_id": EVALUATOR_ID,
                "email": "ravi@nxtwave.co.in",
                "name": "Ravi Kumar",
                "role": "evaluator",
                "approval_status": "pending",
                "access_token": None,
                "message": "Evaluator registration submitted.",
            }
        ).encode(),
        content_type="application/json",
    )


def _remote_evaluator():
    return {
        "id": EVALUATOR_ID,
        "legacy_uid": None,
        "first_name": "Ravi",
        "last_name": "Kumar",
        "email": "ravi@nxtwave.co.in",
        "role": "evaluator",
        "approval_status": "pending",
        "employee_id": "NW0001",
        "mobile_number": "9876543210",
        "profile_completed": True,
    }


def _evaluator_signup(fake, firebase):
    mirror = AuthMirrorService(firebase=firebase, client=fake)
    return _proxy_client(fake, mirror).post(
        "/auth-v2/register/evaluator/complete",
        json={"email": "Ravi@nxtwave.co.in", "password": "Secret123"},
    )


def test_evaluator_signup_is_mirrored_as_pending():
    fake = FakeAuthClient(users={EVALUATOR_ID: _remote_evaluator()})
    fake.reply = _evaluator_signup_reply()
    firebase = FakeFirebase()

    response = _evaluator_signup(fake, firebase)

    assert response.status_code == 200
    assert fake.user_calls == [EVALUATOR_ID]
    doc = firebase.get_document("users", EVALUATOR_ID)
    assert doc["role"] == "evaluator"
    assert doc["approval_status"] == "pending"
    assert doc["employee_id"] == "NW0001"
    assert doc["mobile_no"] == "+919876543210"


def test_evaluator_signup_is_saved_from_the_answer_when_the_fetch_fails():
    fake = FakeAuthClient()  # GET /internal/users/{id} finds nothing
    fake.reply = _evaluator_signup_reply()
    firebase = FakeFirebase()

    response = _evaluator_signup(fake, firebase)

    assert response.status_code == 200
    doc = firebase.get_document("users", EVALUATOR_ID)
    assert doc["email"] == "ravi@nxtwave.co.in"
    assert doc["role"] == "evaluator"
    assert doc["approval_status"] == "pending"


def test_evaluator_signup_asks_to_try_again_when_nothing_is_saved():
    fake = FakeAuthClient()
    fake.reply = _evaluator_signup_reply()
    firebase = FakeFirebase()
    firebase.set_document = MagicMock(side_effect=RuntimeError("Firestore down"))

    response = _evaluator_signup(fake, firebase)

    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "EVALUATOR_NOT_SAVED"


def test_evaluator_signup_retry_after_email_taken_is_a_success():
    # The first try saved the evaluator, but its answer never reached the user.
    fake = FakeAuthClient()
    fake.reply = ForwardedResponse(
        status_code=409,
        body=b'{"detail":{"code":"EMAIL_TAKEN","message":"An account with this email already exists"}}',
        content_type="application/json",
    )
    firebase = FakeFirebase()
    firebase.set_document(
        "users",
        EVALUATOR_ID,
        {
            "email": "ravi@nxtwave.co.in",
            "name": "Ravi Kumar",
            "role": "evaluator",
            "approval_status": "pending",
        },
    )

    response = _evaluator_signup(fake, firebase)

    assert response.status_code == 200
    assert response.json()["user_id"] == EVALUATOR_ID
    assert response.json()["approval_status"] == "pending"


def test_email_taken_by_anyone_else_is_passed_on():
    fake = FakeAuthClient()
    fake.reply = ForwardedResponse(
        status_code=409,
        body=b'{"detail":{"code":"EMAIL_TAKEN","message":"An account with this email already exists"}}',
        content_type="application/json",
    )
    firebase = FakeFirebase()
    firebase.set_document(
        "users",
        "student-9",
        {"email": "ravi@nxtwave.co.in", "role": "student"},
    )

    response = _evaluator_signup(fake, firebase)

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "EMAIL_TAKEN"


def test_forward_logout_clears_session_cookies():
    fake = FakeAuthClient()
    fake.reply = ForwardedResponse(
        status_code=200,
        body=b'{"message":"Logged out successfully"}',
        content_type="application/json",
        set_cookies=["refresh_token=; Path=/auth; Max-Age=0; HttpOnly; Secure; SameSite=None"],
    )
    response = _proxy_client(fake).post("/auth-v2/logout")
    cookies = _set_cookies(response)
    assert cookies["access_token"]["max-age"] == "0"
    assert cookies["csrf_token"]["max-age"] == "0"

    refresh = [
        morsel
        for header in response.headers.get_list("set-cookie")
        for name, morsel in SimpleCookie(header).items()
        if name == "refresh_token"
    ]
    assert {morsel["path"] for morsel in refresh} == {"/", "/auth-v2"}
    for morsel in refresh:
        assert morsel["max-age"] == "0"
        assert morsel["httponly"]
        assert morsel["secure"]
        assert morsel["samesite"].lower() == "none"


def test_forward_logout_clears_refresh_cookie_even_without_set_cookie():
    fake = FakeAuthClient()
    fake.reply = ForwardedResponse(status_code=204)
    response = _proxy_client(fake).post("/auth-v2/logout")
    cleared = {
        morsel["path"]
        for header in response.headers.get_list("set-cookie")
        for name, morsel in SimpleCookie(header).items()
        if name == "refresh_token" and morsel["max-age"] == "0"
    }
    assert cleared == {"/", "/auth-v2"}


def test_refreshed_cookie_is_sent_back_on_prefixed_path():
    fake = FakeAuthClient()
    fake.reply = ForwardedResponse(
        status_code=200,
        body=b'{"message":"ok"}',
        content_type="application/json",
        set_cookies=["refresh_token=rotated; Path=/auth; Max-Age=604800; HttpOnly"],
    )
    client = _proxy_client(fake)
    client.post("/auth-v2/refresh")
    # A path-scoped cookie jar sends it to any path, like /api/auth-v2/refresh.
    assert client.cookies.get("refresh_token", path="/") == "rotated"


def test_forward_timeout_and_unreachable():
    fake = FakeAuthClient()
    fake.reply = requests.Timeout()
    assert _proxy_client(fake).get("/auth-v2/me").status_code == 504
    fake.reply = requests.ConnectionError()
    response = _proxy_client(fake).get("/auth-v2/me")
    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "AUTH_SERVICE_UNAVAILABLE"


def test_cookie_session_token_is_sent_as_bearer_only_for_auth_service_tokens():
    key = _rsa_key()
    fake = FakeAuthClient()
    client = _proxy_client(fake)

    auth_token = _token(key)
    client.cookies.set("access_token", auth_token)
    client.get("/auth-v2/me")
    assert fake.forwarded[-1]["headers"]["Authorization"] == f"Bearer {auth_token}"

    firebase_like = jwt.encode(
        {"iss": "https://session.firebase.google.com/proj", "sub": "u1"},
        "test-key-long-enough-for-hs256-ok",
        algorithm="HS256",
    )
    client.cookies.set("access_token", firebase_like)
    client.get("/auth-v2/me")
    assert "Authorization" not in fake.forwarded[-1]["headers"]


def test_set_cookie_headers_are_read_one_by_one():
    session = MagicMock()
    raw = MagicMock()
    raw.headers.getlist.return_value = ["a=1; Path=/auth", "b=2; Path=/auth"]
    session.request.return_value = MagicMock(
        status_code=200, content=b"{}", headers={"Content-Type": "application/json"}, raw=raw
    )
    forwarded = AuthServiceClient(session=session).forward("GET", "/auth/me")
    assert forwarded.set_cookies == ["a=1; Path=/auth", "b=2; Path=/auth"]
    assert session.request.call_args.args == ("GET", f"{AUTH_URL}/auth/me")


# ----- tokens ----------------------------------------------------------------


def test_verifier_accepts_valid_token_and_caches_jwks():
    key = _rsa_key()
    fake = FakeAuthClient(jwks={"keys": [_jwk(key, "k1")]})
    verifier = AuthServiceTokenVerifier(fake)
    assert verifier.verify(_token(key))["sub"] == STUDENT_ID
    verifier.verify(_token(key))
    assert fake.jwks_calls == 1


def test_verifier_rejects_expired_wrong_issuer_and_bad_signature():
    key = _rsa_key()
    verifier = AuthServiceTokenVerifier(FakeAuthClient(jwks={"keys": [_jwk(key, "k1")]}))
    with pytest.raises(AuthServiceTokenError, match="expired"):
        verifier.verify(_token(key, exp=int(time.time()) - 120))
    with pytest.raises(AuthServiceTokenError):
        verifier.verify(_token(key, iss="someone-else"))
    with pytest.raises(AuthServiceTokenError):
        verifier.verify(_token(_rsa_key()))


def test_verifier_allows_small_clock_difference():
    key = _rsa_key()
    verifier = AuthServiceTokenVerifier(FakeAuthClient(jwks={"keys": [_jwk(key, "k1")]}))
    issued = int(time.time()) + 30
    assert verifier.verify(_token(key, iat=issued, exp=issued + 900))["sub"] == STUDENT_ID


def test_verifier_rejects_iat_far_in_the_future():
    key = _rsa_key()
    verifier = AuthServiceTokenVerifier(FakeAuthClient(jwks={"keys": [_jwk(key, "k1")]}))
    issued = int(time.time()) + 300
    with pytest.raises(AuthServiceTokenError, match="not yet valid"):
        verifier.verify(_token(key, iat=issued, exp=issued + 900))


def test_verifier_accepts_new_kid_after_one_reload():
    # The local auth service makes a new key on every restart.
    old_key, new_key = _rsa_key(), _rsa_key()
    fake = FakeAuthClient(jwks={"keys": [_jwk(old_key, "dev-old")]})
    verifier = AuthServiceTokenVerifier(fake)
    verifier.verify(_token(old_key, kid="dev-old"))

    fake.jwks = {"keys": [_jwk(new_key, "dev-new")]}
    later = time.monotonic() + MIN_REFRESH_SECONDS
    with patch("app.services.auth_service_tokens.time.monotonic", return_value=later):
        assert verifier.verify(_token(new_key, kid="dev-new"))["sub"] == STUDENT_ID
        verifier.verify(_token(new_key, kid="dev-new"))
    assert fake.jwks_calls == 2


def test_verifier_reloads_jwks_for_unknown_kid():
    old_key, new_key = _rsa_key(), _rsa_key()
    fake = FakeAuthClient(jwks={"keys": [_jwk(old_key, "old")]})
    verifier = AuthServiceTokenVerifier(fake)
    verifier.verify(_token(old_key, kid="old"))

    fake.jwks = {"keys": [_jwk(new_key, "new")]}
    verifier._loaded_at = 0  # past the refresh window
    assert verifier.verify(_token(new_key, kid="new"))["sub"] == STUDENT_ID
    assert fake.jwks_calls == 2

    # A made-up kid inside the refresh window does not hit the auth service again.
    with pytest.raises(AuthServiceTokenError, match="Unknown signing key"):
        verifier.verify(_token(new_key, kid="nope"))
    assert fake.jwks_calls == 2


# ----- get_current_user with both kinds of token -----------------------------


def _authenticate(token, firebase, fake):
    user_service = MagicMock()
    user_service.firebase = firebase
    with (
        patch.object(
            auth_middleware, "default_verifier", return_value=AuthServiceTokenVerifier(fake)
        ),
        patch.object(
            auth_middleware,
            "AuthMirrorService",
            side_effect=lambda firebase: AuthMirrorService(firebase=firebase, client=fake),
        ),
    ):
        return auth_middleware._authenticate_token(token, MagicMock(), user_service)


def test_auth_service_token_builds_current_user_from_internal_api():
    key = _rsa_key()
    firebase = FakeFirebase()
    fake = FakeAuthClient(jwks={"keys": [_jwk(key, "k1")]}, users={STUDENT_ID: _remote_user()})

    user = _authenticate(_token(key), firebase, fake)

    assert user.user_id == STUDENT_ID
    assert user.email == "asha@example.com"
    assert user.role == "student"
    assert user.name == "Asha Rao"
    assert user.product_id == PRODUCT_ID
    assert user.product_category == "NIAT"
    assert user.university_id == UNIVERSITY_ID
    assert user.batch_id == BATCH_ID
    assert user.approval_status is None  # same as a Firebase student
    assert user.profile_completed is True
    assert fake.user_calls == [STUDENT_ID]

    # Next request reads the mirror only.
    _authenticate(_token(key), firebase, fake)
    assert fake.user_calls == [STUDENT_ID]


def _remote_staff(**overrides):
    user = {
        "id": STAFF_ID,
        "legacy_uid": None,
        "first_name": "Sita",
        "last_name": "Rao",
        "email": "sita@example.com",
        "role": "admin",
        "custom_role_id": None,
        "employee_id": None,
        "mobile_number": None,
        "profile_completed": False,
        "email_verified": False,
        "phone_verified": False,
        "is_active": True,
    }
    user.update(overrides)
    return user


def _staff_token(key, role, **claims):
    # Staff tokens carry no catalog ids.
    return _token(
        key,
        sub=STAFF_ID,
        role=role,
        product_id=None,
        product_category=None,
        university_id=None,
        batch_id=None,
        **claims,
    )


def test_admin_from_the_auth_service_must_finish_the_profile():
    key = _rsa_key()
    firebase = FakeFirebase()
    fake = FakeAuthClient(jwks={"keys": [_jwk(key, "k1")]}, users={STAFF_ID: _remote_staff()})

    user = _authenticate(_staff_token(key, "admin", profile_completed=False), firebase, fake)

    assert (user.user_id, user.role, user.email) == (STAFF_ID, "admin", "sita@example.com")
    assert user.profile_completed is False
    assert "overview" in user.permissions
    assert firebase.get_document("users", STAFF_ID)["auth_source"] == "auth_service"
    # The first-login profile stays on the backend routes.
    with pytest.raises(HTTPException) as exc:
        auth_middleware._enforce_profile_ready(user, "/admin/overview")
    assert exc.value.detail["code"] == "PROFILE_INCOMPLETE"
    auth_middleware._enforce_profile_ready(user, "/auth/profile/complete")


def test_custom_role_permissions_come_from_firestore_not_the_token():
    key = _rsa_key()
    firebase = FakeFirebase()
    firebase.set_document(
        "roles", "campus-team", {"name": "Campus Team", "permissions": ["themes"]}
    )
    remote = _remote_staff(role="custom", custom_role_id="campus-team", profile_completed=True)
    fake = FakeAuthClient(jwks={"keys": [_jwk(key, "k1")]}, users={STAFF_ID: remote})

    user = _authenticate(_staff_token(key, "custom", permissions=["overview"]), firebase, fake)

    assert (user.role, user.custom_role_id) == ("custom", "campus-team")
    assert user.permissions == ["themes"]

    # Firestore changes the role; a later token with the old role doesn't undo it.
    firebase.update_document("users", STAFF_ID, {"role": "admin", "custom_role_id": None})
    user = _authenticate(_staff_token(key, "custom"), firebase, fake)
    assert user.role == "admin"
    assert fake.user_calls == [STAFF_ID]


def test_pending_evaluator_token_is_kept_out_of_evaluator_screens():
    key = _rsa_key()
    firebase = FakeFirebase()
    remote = _remote_staff(role="evaluator", approval_status="pending", profile_completed=True)
    fake = FakeAuthClient(jwks={"keys": [_jwk(key, "k1")]}, users={STAFF_ID: remote})

    user = _authenticate(_staff_token(key, "evaluator"), firebase, fake)

    assert (user.role, user.approval_status) == ("evaluator", "pending")
    with pytest.raises(HTTPException) as exc:
        auth_middleware.get_active_user(user)
    assert exc.value.status_code == 403

    # Approved in Challazo: Firestore decides, no new fetch.
    firebase.update_document("users", STAFF_ID, {"approval_status": "approved"})
    user = _authenticate(_staff_token(key, "evaluator"), firebase, fake)
    assert auth_middleware.get_active_user(user).approval_status == "approved"


def test_migrated_super_admin_keeps_their_firebase_profile():
    key = _rsa_key()
    firebase = FakeFirebase()
    profile = {"email": "boss@example.com", "name": "Boss", "role": "super_admin"}
    firebase.set_document("users", "fb-super", profile)
    fake = FakeAuthClient(jwks={"keys": [_jwk(key, "k1")]})

    user = _authenticate(_staff_token(key, "super_admin", legacy_uid="fb-super"), firebase, fake)

    assert (user.user_id, user.role) == ("fb-super", "super_admin")
    assert firebase.get_document("users", "fb-super") == profile
    assert fake.user_calls == []


def test_staff_token_with_a_firebase_accounts_email_is_not_linked():
    key = _rsa_key()
    firebase = FakeFirebase()
    firebase.set_document("users", "fb-admin", {"email": "sita@example.com", "role": "admin"})
    fake = FakeAuthClient(jwks={"keys": [_jwk(key, "k1")]}, users={STAFF_ID: _remote_staff()})

    with pytest.raises(AppError) as exc:
        _authenticate(_staff_token(key, "admin"), firebase, fake)

    assert (exc.value.status_code, exc.value.code) == (409, "AUTH_SERVICE_NOT_LINKED")
    assert firebase.get_document("users", STAFF_ID) is None


def test_invalid_auth_service_token_is_401():
    key = _rsa_key()
    fake = FakeAuthClient(jwks={"keys": [_jwk(key, "k1")]})
    with pytest.raises(HTTPException) as exc:
        _authenticate(_token(key, exp=int(time.time()) - 120), FakeFirebase(), fake)
    assert exc.value.status_code == 401


def test_unknown_auth_service_user_is_404():
    key = _rsa_key()
    fake = FakeAuthClient(jwks={"keys": [_jwk(key, "k1")]})
    with pytest.raises(AppError) as exc:
        _authenticate(_token(key), FakeFirebase(), fake)
    assert exc.value.status_code == 404


def test_firebase_token_still_uses_firebase_even_with_auth_service_on():
    firebase = MagicMock()
    firebase.verify_auth_token.return_value = {"uid": "fb-1"}
    user_service = MagicMock()
    user_service.get_user.return_value = {"email": "f@b.com", "role": "student", "name": "F"}
    verifier = MagicMock()
    token = jwt.encode(
        {"iss": "https://securetoken.google.com/proj", "sub": "fb-1"},
        "test-key-long-enough-for-hs256-ok",
        algorithm="HS256",
    )
    with patch.object(auth_middleware, "default_verifier", return_value=verifier):
        user = auth_middleware._authenticate_token(token, firebase, user_service)
    assert user.user_id == "fb-1"
    firebase.verify_auth_token.assert_called_once_with(token, check_revoked=True)
    verifier.verify.assert_not_called()


def test_firebase_flow_unchanged_when_switch_off_and_url_empty(monkeypatch):
    monkeypatch.setenv("AUTH_SERVICE_URL", "")
    firebase = MagicMock()
    firebase.verify_auth_token.return_value = {"uid": "fb-1"}
    user_service = MagicMock()
    user_service.get_user.return_value = {"email": "f@b.com", "role": "admin", "name": "F"}
    user = auth_middleware._authenticate_token("aaa.bbb.ccc", firebase, user_service)
    assert user.role == "admin"

    app.dependency_overrides[get_app_settings_service] = lambda: AppSettingsService(
        firebase=FakeFirebase()
    )
    client = TestClient(app)
    assert client.get("/auth-mode").json() == {"use_auth_service": False}
    logout = client.post("/auth/logout")
    assert logout.status_code == 200
    assert logout.json() == {"message": "Logged out successfully"}


# ----- mirror ----------------------------------------------------------------


def test_mirror_writes_backend_fields():
    firebase = FakeFirebase()
    mirror = AuthMirrorService(firebase=firebase, client=FakeAuthClient())
    mirror.save(_remote_user())
    doc = firebase.get_document("users", STUDENT_ID)
    assert doc["email"] == "asha@example.com"
    assert doc["first_name"] == "Asha"
    assert doc["last_name"] == "Rao"
    assert doc["mobile_no"] == "+919876543210"
    assert "mobile_number" not in doc
    assert doc["niat_id"] == "N123"
    assert doc["auth_source"] == "auth_service"
    assert doc["profile_completed"] is True
    assert doc["created_at"]


def test_mirror_writes_the_10_digit_mobile_as_mobile_no():
    firebase = FakeFirebase()
    mirror = AuthMirrorService(firebase=firebase, client=FakeAuthClient())
    mirror.save(_remote_user(mobile_no=None, mobile_number="9876543210"))
    assert firebase.get_document("users", STUDENT_ID)["mobile_no"] == "+919876543210"


def test_older_mirror_docs_still_give_their_mobile():
    old_doc = {"id": STUDENT_ID, "role": "student", "mobile_number": "+919876543210"}
    assert stored_mobile(old_doc) == "+919876543210"
    assert stored_mobile({**old_doc, "mobile_no": "+919000000000"}) == "+919000000000"
    assert stored_mobile({"id": "x"}) == ""
    assert UserService._user_matches_search(old_doc, "43210")
    assert UserService.to_user_response(STUDENT_ID, old_doc).mobile_no == "+919876543210"


def test_mirror_skips_firebase_owned_ids():
    firebase = FakeFirebase()
    mirror = AuthMirrorService(firebase=firebase, client=FakeAuthClient())
    # Staff are mirrored too now (see test_auth_service_staff.py).
    assert mirror.save(_remote_user(role="evaluator"))["role"] == "evaluator"
    firebase.delete_document("users", STUDENT_ID)

    firebase.set_document("users", STUDENT_ID, {"email": "fb@x.com", "role": "student"})
    mirror.save(_remote_user())
    assert firebase.get_document("users", STUDENT_ID)["email"] == "fb@x.com"


def test_stale_mirror_is_refreshed_from_newer_token():
    firebase = FakeFirebase()
    fake = FakeAuthClient(users={STUDENT_ID: _remote_user(profile_completed=False)})
    mirror = AuthMirrorService(firebase=firebase, client=fake)
    mirror.sync_user(STUDENT_ID)
    synced_at = firebase.get_document("users", STUDENT_ID)["auth_synced_at"]

    # Older token than the last sync: trust the mirror.
    claims = {
        "sub": STUDENT_ID,
        "role": "student",
        "profile_completed": True,
        "iat": synced_at - 60,
    }
    assert mirror.ensure_user(claims)["profile_completed"] is False
    assert len(fake.user_calls) == 1

    # Newer token that disagrees: fetch again.
    fake.users[STUDENT_ID] = _remote_user(profile_completed=True)
    claims["iat"] = synced_at + 60
    assert mirror.ensure_user(claims)["profile_completed"] is True
    assert len(fake.user_calls) == 2


def test_plain_id_strips_hyphens():
    assert plain_id(PRODUCT_UUID) == PRODUCT_ID
    assert plain_id(PRODUCT_ID) == PRODUCT_ID
    assert plain_id(None) is None


def test_mirror_stores_catalog_ids_without_hyphens():
    firebase = FakeFirebase()
    AuthMirrorService(firebase=firebase, client=FakeAuthClient()).save(_remote_user())
    doc = firebase.get_document("users", STUDENT_ID)
    assert doc["product_id"] == PRODUCT_ID
    assert doc["university_id"] == UNIVERSITY_ID
    assert doc["batch_id"] == BATCH_ID


def test_hyphenated_token_ids_do_not_make_the_mirror_stale():
    firebase = FakeFirebase()
    fake = FakeAuthClient(users={STUDENT_ID: _remote_user()})
    mirror = AuthMirrorService(firebase=firebase, client=fake)
    mirror.sync_user(STUDENT_ID)
    synced_at = firebase.get_document("users", STUDENT_ID)["auth_synced_at"]

    claims = {
        "sub": STUDENT_ID,
        "role": "student",
        "product_id": PRODUCT_UUID,
        "product_category": "NIAT",
        "university_id": UNIVERSITY_UUID,
        "batch_id": BATCH_UUID,
        "profile_completed": True,
        "iat": synced_at + 60,
    }
    mirror.ensure_user(claims)
    assert len(fake.user_calls) == 1


def test_old_mirror_with_hyphenated_ids_gives_plain_ids_in_current_user():
    key = _rsa_key()
    firebase = FakeFirebase()
    firebase.set_document(
        "users",
        STUDENT_ID,
        {
            "email": "asha@example.com",
            "name": "Asha Rao",
            "role": "student",
            "product_id": PRODUCT_UUID,
            "product_category": "NIAT",
            "university_id": UNIVERSITY_UUID,
            "batch_id": BATCH_UUID,
            "profile_completed": True,
            "auth_source": "auth_service",
            "auth_synced_at": int(time.time()) + 60,
        },
    )
    fake = FakeAuthClient(jwks={"keys": [_jwk(key, "k1")]})

    user = _authenticate(_token(key), firebase, fake)

    assert user.product_id == PRODUCT_ID
    assert user.university_id == UNIVERSITY_ID
    assert user.batch_id == BATCH_ID


# ----- users migrated from Firebase (legacy_uid) -----------------------------

LEGACY_UID = "Xk3fFirebaseUid0001"


def test_migrated_user_keeps_firebase_id_and_profile():
    key = _rsa_key()
    firebase = FakeFirebase()
    profile = {
        "email": "asha@example.com",
        "name": "Asha Rao",
        "role": "student",
        "product_id": PRODUCT_ID,
        "university_id": UNIVERSITY_ID,
        "batch_id": BATCH_ID,
        "team_name": "Rockets",
    }
    firebase.set_document("users", LEGACY_UID, profile)
    fake = FakeAuthClient(jwks={"keys": [_jwk(key, "k1")]})

    user = _authenticate(_token(key, legacy_uid=LEGACY_UID), firebase, fake)

    assert user.user_id == LEGACY_UID
    assert user.name == "Asha Rao"
    assert user.batch_id == BATCH_ID
    assert fake.user_calls == []
    # The Firebase profile is left exactly as it was; nothing under the new id.
    assert firebase.get_document("users", LEGACY_UID) == profile
    assert firebase.get_document("users", STUDENT_ID) is None


def test_migrated_user_without_profile_is_mirrored_under_legacy_uid():
    key = _rsa_key()
    firebase = FakeFirebase()
    fake = FakeAuthClient(jwks={"keys": [_jwk(key, "k1")]}, users={STUDENT_ID: _remote_user()})

    user = _authenticate(_token(key, legacy_uid=LEGACY_UID), firebase, fake)

    assert user.user_id == LEGACY_UID
    assert fake.user_calls == [STUDENT_ID]  # looked up by the auth service id
    assert firebase.get_document("users", LEGACY_UID)["auth_source"] == "auth_service"
    assert firebase.get_document("users", STUDENT_ID) is None


def test_mirror_uses_legacy_uid_from_internal_user():
    # GET /internal/users/{id} returns legacy_uid for a migrated user.
    firebase = FakeFirebase()
    fake = FakeAuthClient(users={STUDENT_ID: _remote_user(legacy_uid=LEGACY_UID)})

    AuthMirrorService(firebase=firebase, client=fake).sync_user(STUDENT_ID)

    assert firebase.get_document("users", LEGACY_UID)["email"] == "asha@example.com"
    assert firebase.get_document("users", STUDENT_ID) is None


def test_login_mirror_uses_legacy_uid():
    fake = FakeAuthClient()
    fake.reply = ForwardedResponse(
        status_code=200,
        body=json.dumps({"access_token": _token(_rsa_key(), legacy_uid=LEGACY_UID)}).encode(),
        content_type="application/json",
    )
    mirror = MagicMock()
    _proxy_client(fake, mirror).post("/auth-v2/login", json={})
    mirror.sync_user.assert_called_once_with(STUDENT_ID, user_id=LEGACY_UID)


# ----- catalog ---------------------------------------------------------------


def test_product_changes_are_sent_to_auth_service():
    fake = FakeAuthClient()
    service = ProductService(firebase=FakeFirebase(), catalog=fake)
    product = service.create_product(ProductCreateRequest(name="Academy", category="NON_NIAT"))
    service.update_product(product["id"], ProductUpdateRequest(name="Academy Plus"))
    service.delete_product(product["id"])

    assert [kind for kind, _ in fake.pushed] == ["products", "products"]
    assert fake.pushed[1][1]["name"] == "Academy Plus"
    assert fake.removed == [("products", product["id"])]


def test_university_and_batch_changes_are_sent():
    fake = FakeAuthClient()
    service = UniversityService(firebase=FakeFirebase(), catalog=fake)
    uni = service.create_university(
        UniversityCreateRequest(name="NIAT Hyd", location="Hyderabad", college_type="NIAT"),
        "admin-1",
    )
    batch = service.create_batch(
        uni["id"], BatchCreateRequest(name="2026", total_students=100), "admin-1"
    )
    service.delete_university(uni["id"])

    assert [kind for kind, _ in fake.pushed] == ["universities", "batches"]
    assert fake.removed == [("batches", batch["id"]), ("universities", uni["id"])]


def test_catalog_failure_does_not_fail_the_change():
    session = MagicMock()
    session.request.side_effect = requests.ConnectionError("down")
    service = ProductService(firebase=FakeFirebase(), catalog=AuthServiceClient(session=session))
    product = service.create_product(ProductCreateRequest(name="Academy", category="NON_NIAT"))
    assert service.get_product(product["id"])
    call = session.request.call_args
    assert call.args == ("PUT", f"{AUTH_URL}/internal/catalog/products/{product['id']}")
    assert call.kwargs["headers"]["X-Internal-Secret"] == "test-secret"


def test_catalog_is_skipped_without_url(monkeypatch):
    monkeypatch.setenv("AUTH_SERVICE_URL", "")
    session = MagicMock()
    service = ProductService(firebase=FakeFirebase(), catalog=AuthServiceClient(session=session))
    service.create_product(ProductCreateRequest(name="Academy", category="NON_NIAT"))
    session.request.assert_not_called()


def _sync_client(fake: FakeAuthClient) -> TestClient:
    firebase = FakeFirebase()
    products = ProductService(firebase=firebase, catalog=fake)
    universities = UniversityService(firebase=firebase, catalog=fake)
    products.create_product(ProductCreateRequest(name="Academy", category="NON_NIAT"))
    uni = universities.create_university(
        UniversityCreateRequest(name="NIAT Hyd", location="Hyderabad", college_type="NIAT"),
        "admin-1",
    )
    universities.create_batch(
        uni["id"], BatchCreateRequest(name="2026", total_students=100), "admin-1"
    )
    app.dependency_overrides[get_product_service] = lambda: products
    app.dependency_overrides[get_university_service] = lambda: universities
    app.dependency_overrides[get_super_admin_user] = lambda: CurrentUser(
        user_id="super-1", email="s@x.com", name="Super", role="super_admin"
    )
    return TestClient(app)


def test_sync_catalog_sends_full_lists():
    fake = FakeAuthClient()
    response = _sync_client(fake).post("/admin/auth-service/sync-catalog")
    assert response.status_code == 200
    assert response.json()["products"] == 1
    assert response.json()["universities"] == 1
    assert response.json()["batches"] == 1
    sent = fake.synced[0]
    assert sent["products"][0]["name"] == "Academy"
    assert sent["batches"][0]["name"] == "2026"


def test_sync_catalog_errors(monkeypatch):
    fake = FakeAuthClient()
    client = _sync_client(fake)

    fake.sync_catalog = MagicMock(side_effect=InfrastructureError("Catalog sync failed with 500"))
    response = client.post("/admin/auth-service/sync-catalog")
    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "AUTH_SERVICE_SYNC_FAILED"

    monkeypatch.setenv("AUTH_SERVICE_URL", "")
    response = client.post("/admin/auth-service/sync-catalog")
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "AUTH_SERVICE_NOT_CONFIGURED"


def test_sync_catalog_client_posts_with_secret_and_raises_on_failure():
    session = MagicMock()
    session.request.return_value = MagicMock(status_code=200, content=b"")
    client = AuthServiceClient(session=session)
    client.sync_catalog({"products": [], "universities": [], "batches": []})
    call = session.request.call_args
    assert call.args == ("POST", f"{AUTH_URL}/internal/catalog/sync")
    assert call.kwargs["headers"]["X-Internal-Secret"] == "test-secret"

    session.request.side_effect = requests.Timeout()
    with pytest.raises(InfrastructureError):
        client.sync_catalog({"products": [], "universities": [], "batches": []})


# ----- deleting a user -------------------------------------------------------


def _error_response(status_code, code=None):
    response = MagicMock(status_code=status_code)
    if code:
        response.json.return_value = {"detail": {"code": code, "message": "x"}}
    else:
        response.json.side_effect = ValueError("no json")
    return response


def test_delete_user_client_sends_delete_with_secret():
    session = MagicMock()
    session.request.return_value = MagicMock(status_code=204)
    AuthServiceClient(session=session).delete_user(STUDENT_ID)
    call = session.request.call_args
    assert call.args == ("DELETE", f"{AUTH_URL}/internal/users/{STUDENT_ID}")
    assert call.kwargs["headers"]["X-Internal-Secret"] == "test-secret"


def test_delete_user_client_treats_unknown_user_as_already_deleted():
    session = MagicMock()
    session.request.return_value = _error_response(404, "USER_NOT_FOUND")
    AuthServiceClient(session=session).delete_user(STUDENT_ID)


@pytest.mark.parametrize(
    "reply, status_code, code",
    [
        # The route does not exist yet: Spring answers 405 for DELETE on the GET path.
        (_error_response(405, "METHOD_NOT_ALLOWED"), 502, "AUTH_SERVICE_DELETE_FAILED"),
        # A 404 that is not about the user (for example a missing route) is a failure.
        (_error_response(404, "NOT_FOUND"), 502, "AUTH_SERVICE_DELETE_FAILED"),
        (_error_response(500), 502, "AUTH_SERVICE_DELETE_FAILED"),
        (requests.Timeout(), 504, "AUTH_SERVICE_TIMEOUT"),
        (requests.ConnectionError(), 502, "AUTH_SERVICE_UNAVAILABLE"),
    ],
)
def test_delete_user_client_errors(reply, status_code, code):
    session = MagicMock()
    if isinstance(reply, Exception):
        session.request.side_effect = reply
    else:
        session.request.return_value = reply
    with pytest.raises(AuthServiceCallError) as exc:
        AuthServiceClient(session=session).delete_user(STUDENT_ID)
    assert exc.value.status_code == status_code
    assert exc.value.code == code


def test_delete_user_client_without_url(monkeypatch):
    monkeypatch.setenv("AUTH_SERVICE_URL", "")
    session = MagicMock()
    with pytest.raises(AuthServiceCallError) as exc:
        AuthServiceClient(session=session).delete_user(STUDENT_ID)
    assert exc.value.status_code == 503
    assert exc.value.code == "AUTH_SERVICE_DISABLED"
    session.request.assert_not_called()


def _student_with_team(firebase, auth_source=None):
    student = {"role": "student", "email": "asha@example.com", "name": "Asha Rao"}
    if auth_source:
        student["auth_source"] = auth_source
    firebase.set_document("users", STUDENT_ID, student)
    firebase.set_document(
        "hackathon_enrollments", "enr-1", {"user_id": STUDENT_ID, "hackathon_id": "hack"}
    )


def test_deleting_auth_service_student_deletes_there_first():
    firebase = FakeFirebase()
    _student_with_team(firebase, auth_source="auth_service")
    fake = FakeAuthClient()

    UserService(firebase=firebase, auth_service=fake).delete_student_account(STUDENT_ID)

    assert fake.deleted == [STUDENT_ID]
    assert firebase.get_document("users", STUDENT_ID) is None
    assert firebase.get_document("hackathon_enrollments", "enr-1") is None


def test_failed_auth_service_delete_keeps_the_firestore_copy():
    firebase = FakeFirebase()
    _student_with_team(firebase, auth_source="auth_service")
    fake = FakeAuthClient()
    fake.delete_error = AuthServiceCallError(
        "down", code="AUTH_SERVICE_UNAVAILABLE", status_code=502
    )

    with pytest.raises(AuthServiceCallError):
        UserService(firebase=firebase, auth_service=fake).delete_student_account(STUDENT_ID)

    assert firebase.get_document("users", STUDENT_ID) is not None
    assert firebase.get_document("hackathon_enrollments", "enr-1") is not None


def test_deleting_firebase_student_also_deletes_in_auth_service_by_firestore_id():
    # A migrated student: their Firestore id is the auth service's legacy_uid.
    firebase = FakeFirebase()
    _student_with_team(firebase)
    fake = FakeAuthClient()

    UserService(firebase=firebase, auth_service=fake).delete_student_account(STUDENT_ID)

    assert fake.deleted == [STUDENT_ID]
    assert firebase.get_document("users", STUDENT_ID) is None


def test_deleting_a_student_without_url_deletes_nothing(monkeypatch):
    # The login only lives in the auth service, so it can't be left behind.
    monkeypatch.setenv("AUTH_SERVICE_URL", "")
    firebase = FakeFirebase()
    _student_with_team(firebase)

    with pytest.raises(AuthServiceCallError) as exc:
        UserService(firebase=firebase, auth_service=AuthServiceClient()).delete_student_account(
            STUDENT_ID
        )

    assert exc.value.code == "AUTH_SERVICE_DISABLED"
    assert firebase.get_document("users", STUDENT_ID) is not None


def test_student_not_in_auth_service_is_still_deleted():
    firebase = FakeFirebase()
    _student_with_team(firebase)
    session = MagicMock()
    session.request.return_value = _error_response(404, "USER_NOT_FOUND")

    UserService(
        firebase=firebase, auth_service=AuthServiceClient(session=session)
    ).delete_student_account(STUDENT_ID)

    assert session.request.call_args.args == (
        "DELETE",
        f"{AUTH_URL}/internal/users/{STUDENT_ID}",
    )
    assert firebase.get_document("users", STUDENT_ID) is None
    assert firebase.get_document("hackathon_enrollments", "enr-1") is None


def test_other_auth_service_error_stops_a_firebase_student_delete():
    firebase = FakeFirebase()
    _student_with_team(firebase)
    session = MagicMock()
    session.request.return_value = _error_response(400, "BAD_REQUEST")

    with pytest.raises(AuthServiceCallError) as exc:
        UserService(
            firebase=firebase, auth_service=AuthServiceClient(session=session)
        ).delete_student_account(STUDENT_ID)

    assert exc.value.code == "AUTH_SERVICE_DELETE_FAILED"
    assert firebase.get_document("users", STUDENT_ID) is not None
    assert firebase.get_document("hackathon_enrollments", "enr-1") is not None


def test_delete_student_route_returns_auth_service_error():
    firebase = FakeFirebase()
    _student_with_team(firebase, auth_source="auth_service")
    fake = FakeAuthClient()
    fake.delete_error = AuthServiceCallError(
        "The auth service did not delete this user (405 METHOD_NOT_ALLOWED)",
        code="AUTH_SERVICE_DELETE_FAILED",
        status_code=502,
    )
    app.dependency_overrides[get_user_service] = lambda: UserService(
        firebase=firebase, auth_service=fake
    )
    app.dependency_overrides[get_super_admin_user] = lambda: CurrentUser(
        user_id="super-1", email="s@x.com", name="Super", role="super_admin"
    )
    client = TestClient(app)

    response = client.delete(f"/admin/user/{STUDENT_ID}")
    assert response.status_code == 502
    assert response.json() == {
        "detail": {
            "code": "AUTH_SERVICE_DELETE_FAILED",
            "message": "The auth service did not delete this user (405 METHOD_NOT_ALLOWED)",
        }
    }
    assert firebase.get_document("users", STUDENT_ID) is not None

    fake.delete_error = None
    response = client.delete(f"/admin/user/{STUDENT_ID}")
    assert response.status_code == 200
    assert firebase.get_document("users", STUDENT_ID) is None
