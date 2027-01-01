"""
HTTP client for challazo-auth-service.

``AUTH_SERVICE_URL`` and ``AUTH_SERVICE_INTERNAL_SECRET`` are required (checked
at startup). The internal API is called with the ``X-Internal-Secret`` header.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any

import requests  # type: ignore[import-untyped]

from app.exceptions import AppError, InfrastructureError


logger = logging.getLogger(__name__)

DEFAULT_ISSUER = "challazo-auth-service"
INTERNAL_SECRET_HEADER = "X-Internal-Secret"

# (connect, read) seconds.
FORWARD_TIMEOUT = (3.05, 15)
INTERNAL_TIMEOUT = (3.05, 5)
CATALOG_SYNC_TIMEOUT = (3.05, 30)
USER_IMPORT_TIMEOUT = (3.05, 60)

# Most users POST /internal/users/import takes in one request.
USER_IMPORT_BATCH_SIZE = 500

CATALOG_KINDS = ("products", "universities", "batches")

PROFILE_PASSWORD_PATH = "/internal/settings/profile-password"
PROFILE_PASSWORD_LOCKED_MESSAGE = "Too many wrong Profile Password attempts. Try again later."

# 409s from POST / PATCH /internal/users the user can fix: passed on as 409, not 502.
TAKEN_MESSAGES = {
    "EMAIL_TAKEN": "This email is already used by another account",
    "PHONE_TAKEN": "This mobile number is already used by another account",
    "EMPLOYEE_ID_TAKEN": "This employee ID is already used by another account",
}


def auth_service_url() -> str:
    return os.getenv("AUTH_SERVICE_URL", "").strip().rstrip("/")


def missing_auth_service_settings() -> list[str]:
    names = ["AUTH_SERVICE_URL", "AUTH_SERVICE_INTERNAL_SECRET"]
    return [name for name in names if not os.getenv(name, "").strip()]


def auth_service_issuer() -> str:
    return os.getenv("AUTH_SERVICE_ISSUER", "").strip() or DEFAULT_ISSUER


class AuthServiceCallError(AppError):
    """An auth service call the main action depends on did not go through."""

    def __init__(self, detail: str, *, code: str, status_code: int):
        super().__init__(detail, code=code)
        self.status_code = status_code


@dataclass
class ForwardedResponse:
    status_code: int
    body: bytes = b""
    content_type: str | None = None
    set_cookies: list[str] = field(default_factory=list)


class AuthServiceClient:
    def __init__(self, session: Any = None):
        self.session = session or requests

    def forward(
        self,
        method: str,
        path: str,
        *,
        params: list[tuple[str, str]] | None = None,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> ForwardedResponse:
        """Send one request on to the auth service as it came in.

        Raises ``requests.Timeout`` / ``requests.RequestException`` when the
        service does not answer.
        """
        response = self.session.request(
            method,
            f"{auth_service_url()}/{path.lstrip('/')}",
            params=params,
            data=body,
            headers=headers or {},
            timeout=FORWARD_TIMEOUT,
            allow_redirects=False,
        )
        return ForwardedResponse(
            status_code=response.status_code,
            body=response.content,
            content_type=response.headers.get("Content-Type"),
            set_cookies=_set_cookie_headers(response),
        )

    def fetch_jwks(self) -> dict[str, Any]:
        response = self.session.get(
            f"{auth_service_url()}/.well-known/jwks.json",
            timeout=INTERNAL_TIMEOUT,
        )
        response.raise_for_status()
        jwks: dict[str, Any] = response.json()
        return jwks

    def fetch_user(self, user_id: str) -> dict[str, Any] | None:
        """``GET /internal/users/{id}`` (auth service id or legacy_uid). None when unknown."""
        return self._get_user(f"/internal/users/{user_id}")

    def fetch_user_by_email(self, email: str) -> dict[str, Any] | None:
        """``GET /internal/users/by-email``. None when unknown."""
        return self._get_user("/internal/users/by-email", params={"email": email})

    def _get_user(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any] | None:
        try:
            response = self.session.get(
                f"{auth_service_url()}{path}",
                params=params,
                headers=self._internal_headers(),
                timeout=INTERNAL_TIMEOUT,
            )
        except requests.RequestException as exc:
            raise InfrastructureError(f"Auth service is unreachable: {exc}") from exc
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise InfrastructureError(
                f"Auth service user lookup failed with {response.status_code}"
            )
        user: dict[str, Any] = response.json()
        return user

    def delete_user(self, user_id: str) -> None:
        """``DELETE /internal/users/{id}``.

        A 404 USER_NOT_FOUND means the user is already gone there, which is
        fine. Anything else raises AuthServiceCallError.
        """
        try:
            response = self.session.request(
                "DELETE",
                f"{auth_service_url()}/internal/users/{user_id}",
                headers=self._internal_headers(),
                timeout=INTERNAL_TIMEOUT,
            )
        except requests.Timeout as exc:
            raise AuthServiceCallError(
                "The auth service did not answer in time",
                code="AUTH_SERVICE_TIMEOUT",
                status_code=504,
            ) from exc
        except requests.RequestException as exc:
            raise AuthServiceCallError(
                "The auth service could not be reached",
                code="AUTH_SERVICE_UNAVAILABLE",
                status_code=502,
            ) from exc

        if response.status_code < 300:
            return
        remote_code = _error_code(response)
        if response.status_code == 404 and remote_code == "USER_NOT_FOUND":
            logger.info("User %s was already gone from the auth service", user_id)
            return
        logger.warning(
            "Auth service refused to delete user %s: %s %s",
            user_id,
            response.status_code,
            remote_code,
        )
        raise AuthServiceCallError(
            f"The auth service did not delete this user ({response.status_code} {remote_code})",
            code="AUTH_SERVICE_DELETE_FAILED",
            status_code=502,
        )

    def import_users(self, users: list[dict[str, Any]]) -> dict[str, Any]:
        """``POST /internal/users/import`` with ``{"users": [...]}``.

        The body holds Firebase password hashes, so it is never logged and
        never put in an error. Raises InfrastructureError when the call fails.
        """
        if len(users) > USER_IMPORT_BATCH_SIZE:
            raise ValueError(f"At most {USER_IMPORT_BATCH_SIZE} users per import request")
        try:
            response = self.session.request(
                "POST",
                f"{auth_service_url()}/internal/users/import",
                data=_to_json({"users": users}),
                headers={**self._internal_headers(), "Content-Type": "application/json"},
                timeout=USER_IMPORT_TIMEOUT,
            )
        except requests.RequestException as exc:
            raise InfrastructureError(f"Auth service is unreachable: {type(exc).__name__}") from exc
        if response.status_code >= 300:
            code = _error_code(response)
            raise InfrastructureError(
                f"User import failed with {response.status_code} {code}".strip()
            )
        try:
            result = response.json()
        except ValueError:
            return {}
        return result if isinstance(result, dict) else {}

    # ----- staff and roles -------------------------------------------------
    # Firestore is written first, except on create (it needs the new id).
    # Calls that must go through raise AuthServiceCallError; the push_* / try_*
    # calls only log.

    def create_user(self, user: dict[str, Any]) -> str:
        """
        ``POST /internal/users``; returns the created user's ``id``.
        The body may hold a password: never logged.
        """
        response = self._must("POST", "/internal/users", user)
        try:
            created = response.json()
        except ValueError:
            created = None
        user_id = created.get("id") if isinstance(created, dict) else None
        if not user_id:
            raise AuthServiceCallError(
                "The auth service did not return the new user's id",
                code="AUTH_SERVICE_SYNC_FAILED",
                status_code=502,
            )
        return str(user_id)

    def update_user(self, user_id: str, fields: dict[str, Any]) -> None:
        """``PATCH /internal/users/{id}``. A user the auth service doesn't have is skipped."""
        self._must("PATCH", f"/internal/users/{user_id}", fields, missing_ok=True)

    def try_update_user(self, user_id: str, fields: dict[str, Any]) -> None:
        """Like update_user, but a failure is only logged."""
        try:
            self.update_user(user_id, fields)
        except AuthServiceCallError as exc:
            logger.warning("Auth service update of user %s failed: %s", user_id, exc)

    def push_role(self, role_id: str, name: str, permissions: list[str]) -> None:
        """``PUT /internal/roles/{id}``. Never raises."""
        self._try("PUT", f"/internal/roles/{role_id}", {"name": name, "permissions": permissions})

    def rename_role(self, role_id: str, new_id: str, name: str) -> None:
        """``POST /internal/roles/{id}/rename``. Never raises."""
        self._try("POST", f"/internal/roles/{role_id}/rename", {"new_id": new_id, "name": name})

    def remove_role(self, role_id: str) -> None:
        """``DELETE /internal/roles/{id}``. Never raises; a 404 is fine."""
        self._try("DELETE", f"/internal/roles/{role_id}", None)

    # ----- registration settings -------------------------------------------
    # The auth service owns the email code switches and the "verify your
    # account" release. Super Admin reaches them through these calls; a 400
    # from the auth service is passed on as a 400 with its message.

    def registration_settings(self) -> dict[str, Any]:
        """``GET /internal/settings/registration``."""
        return self._must_json("GET", "/internal/settings/registration", None)

    def save_registration_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        """``PUT /internal/settings/registration``."""
        return self._must_json("PUT", "/internal/settings/registration", settings)

    def release_verification(self, batch_size: int, released_by: str) -> dict[str, Any]:
        """``POST /internal/settings/registration/release``."""
        body = {"batch_size": batch_size, "released_by": released_by}
        return self._must_json("POST", "/internal/settings/registration/release", body)

    def mark_verification_required(self, emails: list[str]) -> dict[str, Any]:
        """``POST /internal/users/verification-required``; answers ``updated`` / ``not_found``."""
        if len(emails) > USER_IMPORT_BATCH_SIZE:
            raise ValueError(f"At most {USER_IMPORT_BATCH_SIZE} emails per request")
        return self._must_json("POST", "/internal/users/verification-required", {"emails": emails})

    # ----- Profile Password ------------------------------------------------
    # The Super Admin Profile Password (Reset Database, Delete hackathon) is
    # kept by the auth service. A wrong password comes back as
    # PROFILE_PASSWORD_INCORRECT (400), too many wrong tries as 429
    # PROFILE_PASSWORD_LOCKED.

    def profile_password_status(self) -> dict[str, Any]:
        """``GET /internal/settings/profile-password``: ``configured``, ``is_default``."""
        return self._must_json("GET", PROFILE_PASSWORD_PATH, None)

    def verify_profile_password(self, password: str) -> bool:
        """``POST .../verify``. False for a wrong password; raises when it can't be checked."""
        try:
            response = self._profile_password_call(
                "POST", f"{PROFILE_PASSWORD_PATH}/verify", {"password": password}
            )
        except AuthServiceCallError as exc:
            if exc.code == "PROFILE_PASSWORD_INCORRECT":
                return False
            raise
        try:
            result = response.json()
        except ValueError:
            result = None
        if not isinstance(result, dict):
            raise AuthServiceCallError(
                "The auth service sent an answer that could not be read",
                code="AUTH_SERVICE_SYNC_FAILED",
                status_code=502,
            )
        return result.get("valid") is True

    def change_profile_password(self, current: str, new: str, changed_by: str) -> None:
        """``PUT /internal/settings/profile-password``."""
        body = {"current_password": current, "new_password": new, "changed_by": changed_by}
        self._profile_password_call("PUT", PROFILE_PASSWORD_PATH, body)

    def import_profile_password(self, stored: dict[str, Any]) -> dict[str, Any]:
        """
        ``POST .../import``: the salt, hash and iterations kept in Firestore before.
        409 ``PROFILE_PASSWORD_ALREADY_SET`` when it was already changed there.
        """
        response = self._profile_password_call("POST", f"{PROFILE_PASSWORD_PATH}/import", stored)
        try:
            result = response.json()
        except ValueError:
            result = None
        return result if isinstance(result, dict) else {}

    def _profile_password_call(
        self, method: str, path: str, body: dict[str, Any]
    ) -> requests.Response:
        # The body holds a password: log the path and the answer, never the body.
        response = self._internal_call(method, path, body)
        if response.status_code < 300:
            return response
        code = _error_code(response)
        if code == "PROFILE_PASSWORD_LOCKED" or response.status_code == 429:
            raise AuthServiceCallError(
                _error_message(response) or PROFILE_PASSWORD_LOCKED_MESSAGE,
                code="PROFILE_PASSWORD_LOCKED",
                status_code=429,
            )
        if code == "PROFILE_PASSWORD_ALREADY_SET":
            raise AuthServiceCallError(
                _error_message(response) or "The auth service already has a Profile Password",
                code=code,
                status_code=409,
            )
        if code == "PROFILE_PASSWORD_INCORRECT":
            raise AuthServiceCallError(
                "Profile password is incorrect",
                code="PROFILE_PASSWORD_INCORRECT",
                status_code=400,
            )
        if response.status_code == 400:
            raise AuthServiceCallError(
                _error_message(response) or "The auth service refused this change",
                code=code or "BAD_REQUEST",
                status_code=400,
            )
        reason = f"{response.status_code} {code}".strip()
        logger.warning("Auth service %s %s answered %s", method, path, reason)
        raise AuthServiceCallError(
            f"The auth service refused this change ({reason})",
            code="AUTH_SERVICE_SYNC_FAILED",
            status_code=502,
        )

    def _must_json(self, method: str, path: str, body: dict[str, Any] | None) -> dict[str, Any]:
        response = self._must(method, path, body, refused_as_400=True)
        try:
            result = response.json()
        except ValueError:
            result = None
        if not isinstance(result, dict):
            raise AuthServiceCallError(
                "The auth service sent an answer that could not be read",
                code="AUTH_SERVICE_SYNC_FAILED",
                status_code=502,
            )
        return result

    def sync_roles(self, roles: list[dict[str, Any]]) -> dict[str, Any]:
        """``POST /internal/roles/sync``. Raises InfrastructureError when the call fails."""
        try:
            response = self.session.request(
                "POST",
                f"{auth_service_url()}/internal/roles/sync",
                data=_to_json({"roles": roles}),
                headers={**self._internal_headers(), "Content-Type": "application/json"},
                timeout=CATALOG_SYNC_TIMEOUT,
            )
        except requests.RequestException as exc:
            raise InfrastructureError(f"Auth service is unreachable: {exc}") from exc
        if response.status_code >= 300:
            code = _error_code(response)
            raise InfrastructureError(
                f"Role sync failed with {response.status_code} {code}".strip()
            )
        try:
            result = response.json()
        except ValueError:
            return {}
        return result if isinstance(result, dict) else {}

    def _must(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        *,
        missing_ok: bool = False,
        refused_as_400: bool = False,
    ) -> requests.Response:
        response = self._internal_call(method, path, body)
        if response.status_code < 300:
            return response
        remote_code = _error_code(response)
        if refused_as_400 and response.status_code == 400:
            logger.info("%s %s: the auth service answered 400 %s", method, path, remote_code)
            raise AuthServiceCallError(
                _error_message(response) or "The auth service refused this change",
                code=remote_code or "BAD_REQUEST",
                status_code=400,
            )
        if missing_ok and response.status_code == 404 and remote_code == "USER_NOT_FOUND":
            logger.info("%s %s: the auth service has no such user", method, path)
            return response
        if response.status_code == 409 and remote_code in TAKEN_MESSAGES:
            logger.info("%s %s: the auth service answered 409 %s", method, path, remote_code)
            raise AuthServiceCallError(
                TAKEN_MESSAGES[remote_code], code=remote_code, status_code=409
            )
        # The auth service's message names the field (e.g. "password: Password
        # must contain at least 1 letter and 1 number"). It never repeats a value.
        remote_message = _error_message(response)
        logger.warning(
            "Auth service refused %s %s: %s %s %s",
            method,
            path,
            response.status_code,
            remote_code,
            remote_message,
        )
        reason = f"{response.status_code} {remote_code}".strip()
        if remote_message:
            reason = f"{reason}: {remote_message}"
        raise AuthServiceCallError(
            f"The auth service refused this change ({reason})",
            code="AUTH_SERVICE_SYNC_FAILED",
            status_code=502,
        )

    def _try(self, method: str, path: str, body: dict[str, Any] | None) -> None:
        try:
            response = self._internal_call(method, path, body)
        except AuthServiceCallError as exc:
            logger.warning("Auth service %s %s failed: %s", method, path, exc)
            return
        if response.status_code >= 300 and not (method == "DELETE" and response.status_code == 404):
            logger.warning(
                "Auth service %s %s answered %s %s",
                method,
                path,
                response.status_code,
                _error_code(response),
            )

    def _internal_call(
        self, method: str, path: str, body: dict[str, Any] | None
    ) -> requests.Response:
        headers = self._internal_headers()
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = _to_json(body)
        try:
            return self.session.request(
                method,
                f"{auth_service_url()}{path}",
                data=data,
                headers=headers,
                timeout=INTERNAL_TIMEOUT,
            )
        except requests.Timeout as exc:
            raise AuthServiceCallError(
                "The auth service did not answer in time",
                code="AUTH_SERVICE_TIMEOUT",
                status_code=504,
            ) from exc
        except requests.RequestException as exc:
            raise AuthServiceCallError(
                "The auth service could not be reached",
                code="AUTH_SERVICE_UNAVAILABLE",
                status_code=502,
            ) from exc

    # ----- catalog ---------------------------------------------------------

    def push_catalog_item(self, kind: str, item: dict[str, Any]) -> None:
        """Create or update one product, university or batch. Never raises."""
        if not item.get("id"):
            return
        self._send_catalog("PUT", f"/internal/catalog/{kind}/{item['id']}", item)

    def remove_catalog_item(self, kind: str, item_id: str) -> None:
        """Delete one product, university or batch. Never raises."""
        if not item_id:
            return
        self._send_catalog("DELETE", f"/internal/catalog/{kind}/{item_id}", None)

    def sync_catalog(self, catalog: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
        """Send the full lists. Raises InfrastructureError when the call fails."""
        try:
            response = self.session.request(
                "POST",
                f"{auth_service_url()}/internal/catalog/sync",
                data=_to_json(catalog),
                headers={**self._internal_headers(), "Content-Type": "application/json"},
                timeout=CATALOG_SYNC_TIMEOUT,
            )
        except requests.RequestException as exc:
            raise InfrastructureError(f"Auth service is unreachable: {exc}") from exc
        if response.status_code >= 300:
            raise InfrastructureError(f"Catalog sync failed with {response.status_code}")
        if not response.content:
            return {}
        try:
            result: dict[str, Any] = response.json()
        except ValueError:
            return {}
        return result

    def _send_catalog(self, method: str, path: str, item: dict[str, Any] | None) -> None:
        headers = self._internal_headers()
        data = None
        if item is not None:
            headers["Content-Type"] = "application/json"
            data = _to_json(item)
        try:
            response = self.session.request(
                method,
                f"{auth_service_url()}{path}",
                data=data,
                headers=headers,
                timeout=INTERNAL_TIMEOUT,
            )
            if response.status_code >= 300 and not (
                method == "DELETE" and response.status_code == 404
            ):
                logger.warning("Catalog %s %s answered %s", method, path, response.status_code)
        except Exception as exc:
            logger.warning("Catalog %s %s failed: %s", method, path, exc)

    @staticmethod
    def _internal_headers() -> dict[str, str]:
        return {INTERNAL_SECRET_HEADER: os.getenv("AUTH_SERVICE_INTERNAL_SECRET", "")}


def _to_json(value: Any) -> bytes:
    return json.dumps(value, default=str).encode("utf-8")


def _error_code(response: requests.Response) -> str:
    """``detail.code`` from an auth service error body, or "" when there is none."""
    try:
        body = response.json()
    except ValueError:
        return ""
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict):
        return str(detail.get("code") or "")
    return ""


def _error_message(response: requests.Response, limit: int = 300) -> str:
    """``detail.message`` (or a plain ``detail``) from an error body, cut to ``limit``."""
    try:
        body = response.json()
    except ValueError:
        return ""
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict):
        detail = detail.get("message")
    return str(detail or "")[:limit]


def _set_cookie_headers(response: requests.Response) -> list[str]:
    # requests folds repeated Set-Cookie headers into one; the raw urllib3
    # headers keep them apart.
    raw_headers = getattr(response.raw, "headers", None)
    if raw_headers is not None and hasattr(raw_headers, "getlist"):
        return list(raw_headers.getlist("Set-Cookie"))
    value = response.headers.get("Set-Cookie")
    return [value] if value else []
