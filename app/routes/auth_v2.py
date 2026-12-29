"""
challazo-auth-service on this API.

    GET  /auth-mode        -> which login the frontend should use (public)
    *    /auth-v2/{path}   -> forwarded to AUTH_SERVICE_URL/auth/{path}

The existing ``/auth/*`` routes are not touched. Cookies the auth service sets
(the refresh token) are re-issued for this domain under ``/``. When a
forwarded answer carries ``access_token``, the usual ``access_token`` and
``csrf_token`` cookies are set too, so the rest of the frontend keeps working.
"""

from __future__ import annotations

import json
import logging
from http.cookies import CookieError, SimpleCookie
from typing import Any

import jwt
import requests  # type: ignore[import-untyped]
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

from app.dependencies import get_app_settings_service, get_firebase
from app.models.settings_model import AuthModeResponse
from app.services.app_settings_service import AppSettingsService
from app.services.auth_mirror_service import AuthMirrorService, challazo_user_id
from app.services.auth_service_client import (
    AuthServiceClient,
    ForwardedResponse,
    auth_service_enabled,
)
from app.services.auth_service_tokens import is_auth_service_token
from app.utils.async_io import run_sync
from app.utils.auth_cookies import (
    AUTH_COOKIE_NAME,
    clear_forwarded_cookie,
    clear_session_cookies,
    new_csrf_token,
    set_auth_cookie,
    set_csrf_cookie,
    set_forwarded_cookie,
)


logger = logging.getLogger(__name__)

mode_router = APIRouter(tags=["auth-v2"])
router = APIRouter(prefix="/auth-v2", tags=["auth-v2"])

PROXY_PREFIX = "/auth-v2"
REFRESH_COOKIE_NAME = "refresh_token"
# The deployed SPA reaches the backend through a prefix (``/api/auth-v2/...``),
# so a cookie scoped to ``/auth-v2`` would never be sent back. Use the root.
FORWARDED_COOKIE_PATH = "/"
# Where the refresh cookie used to live; cleared on logout.
OLD_REFRESH_COOKIE_PATH = PROXY_PREFIX
_FORWARDED_HEADERS = ("content-type", "accept", "accept-language", "user-agent")
# Answers after which users/{id} is created or refreshed.
MIRROR_PATHS = frozenset({"login", "register/complete", "student-profile/complete"})
# The staff first-login profile is this backend's /auth/profile/*, never the
# auth service's own.
REFUSED_PREFIX = "profile/"
# Evaluator sign-up answers without a token (the account waits for approval),
# so it is mirrored from the answer's user_id instead.
EVALUATOR_SIGNUP_PATH = "register/evaluator/complete"
EVALUATOR_PENDING_MESSAGE = (
    "Evaluator registration submitted. Your account is pending admin approval."
)


def get_auth_service_client() -> AuthServiceClient:
    return AuthServiceClient()


def get_auth_mirror(request: Request) -> AuthMirrorService:
    return AuthMirrorService(firebase=get_firebase(request))


@mode_router.get("/auth-mode", response_model=AuthModeResponse)
async def auth_mode(
    service: AppSettingsService = Depends(get_app_settings_service),
) -> AuthModeResponse:
    """
    Read on startup, no login needed.

    ``use_auth_service: true`` means sign-up and login go through ``/auth-v2/*``.
    Otherwise use the existing ``/auth/*`` routes.
    """
    return AuthModeResponse(use_auth_service=await run_sync(service.use_auth_service))


@router.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def forward_to_auth_service(
    path: str,
    request: Request,
    client: AuthServiceClient = Depends(get_auth_service_client),
    mirror: AuthMirrorService = Depends(get_auth_mirror),
) -> Response:
    if not auth_service_enabled():
        return _error(503, "AUTH_SERVICE_DISABLED", "The auth service is not set up")
    if path.strip("/").startswith(REFUSED_PREFIX):
        return _error(404, "NOT_FOUND", "Use /auth/profile/start and /auth/profile/complete")

    body = await request.body()
    try:
        forwarded = await run_sync(
            client.forward,
            request.method,
            f"/auth/{path}",
            params=list(request.query_params.multi_items()),
            body=body or None,
            headers=_outgoing_headers(request),
        )
    except requests.Timeout:
        logger.warning("Auth service timed out on %s /auth/%s", request.method, path)
        return _error(504, "AUTH_SERVICE_TIMEOUT", "The auth service took too long to answer")
    except requests.RequestException as exc:
        logger.warning("Auth service unreachable on %s /auth/%s: %s", request.method, path, exc)
        return _error(502, "AUTH_SERVICE_UNAVAILABLE", "The auth service could not be reached")

    payload = _json_body(forwarded)
    access_token = None
    if 200 <= forwarded.status_code < 300 and isinstance(payload, dict):
        token = payload.get("access_token")
        if isinstance(token, str) and token:
            access_token = token

    if access_token and path.strip("/") in MIRROR_PATHS:
        await run_sync(_mirror_after_auth, mirror, payload, access_token)
    if access_token and path.strip("/") == "login":
        request.state.activity_actor = _login_actor(payload, access_token)

    if path.strip("/") == EVALUATOR_SIGNUP_PATH:
        answer = await run_sync(_evaluator_signup_answer, mirror, forwarded, payload, body)
        if answer is not None:
            return answer

    csrf_token = None
    if access_token and isinstance(payload, dict):
        csrf_token = new_csrf_token()
        payload["csrf_token"] = csrf_token
        response: Response = JSONResponse(content=payload, status_code=forwarded.status_code)
    else:
        response = Response(
            content=forwarded.body,
            status_code=forwarded.status_code,
            media_type=forwarded.content_type,
        )

    _copy_cookies(forwarded.set_cookies, response)
    if access_token:
        set_auth_cookie(response, access_token)
        set_csrf_cookie(response, token=csrf_token)
    if path.strip("/") == "logout":
        clear_session_cookies(response)
        clear_forwarded_cookie(response, REFRESH_COOKIE_NAME, path=FORWARDED_COOKIE_PATH)
        clear_forwarded_cookie(response, REFRESH_COOKIE_NAME, path=OLD_REFRESH_COOKIE_PATH)
    return response


def _mirror_after_auth(mirror: AuthMirrorService, payload: Any, access_token: str) -> None:
    """Create or update ``users/{id}``. A failure is logged; the login still succeeds."""
    try:
        claims = jwt.decode(access_token, options={"verify_signature": False})
        user_id = challazo_user_id(claims) or None
        user = payload.get("user") if isinstance(payload, dict) else None
        if isinstance(user, dict) and user.get("id"):
            mirror.save(user, user_id=user_id)
            return
        if claims.get("sub"):
            mirror.sync_user(str(claims["sub"]), user_id=user_id)
    except Exception:
        logger.exception("Could not mirror the auth service user")


def _login_actor(payload: Any, access_token: str) -> dict[str, str]:
    """Who signed in, for the application log (empty: not logged)."""
    try:
        claims = jwt.decode(access_token, options={"verify_signature": False})
    except jwt.PyJWTError:
        return {}
    body = payload if isinstance(payload, dict) else {}
    return {
        "user_id": challazo_user_id(claims),
        "name": str(body.get("name") or ""),
        "email": str(body.get("email") or claims.get("email") or ""),
        "role": str(body.get("role") or claims.get("role") or ""),
    }


def _evaluator_signup_answer(
    mirror: AuthMirrorService,
    forwarded: ForwardedResponse,
    payload: Any,
    body: bytes,
) -> JSONResponse | None:
    """
    After an evaluator sign-up: put the pending evaluator in ``users/{id}`` so
    admins see it in Pending evaluators.

    The account is fetched from the auth service by the answer's ``user_id``
    (it has the employee ID and mobile); if that fails, the answer itself is
    saved. When nothing can be saved, 502 EVALUATOR_NOT_SAVED asks the user to
    try again. The retry then gets 409 EMAIL_TAKEN from the auth service; that
    is a success when the pending evaluator is already in Firestore. None
    means: send the auth service's answer on as it is.
    """
    if 200 <= forwarded.status_code < 300 and isinstance(payload, dict):
        if _mirror_new_evaluator(mirror, payload):
            return None
        return _error(
            502,
            "EVALUATOR_NOT_SAVED",
            "Your registration could not be saved. Please try again.",
        )
    if forwarded.status_code == 409 and _detail_code(payload) == "EMAIL_TAKEN":
        email = _request_email(body)
        pending = _pending_evaluator(mirror, email) if email else None
        if pending:
            return JSONResponse(
                status_code=200,
                content={
                    "user_id": pending.get("id"),
                    "email": email,
                    "name": pending.get("name") or "",
                    "role": "evaluator",
                    "approval_status": "pending",
                    "message": EVALUATOR_PENDING_MESSAGE,
                },
            )
    return None


def _mirror_new_evaluator(mirror: AuthMirrorService, payload: dict[str, Any]) -> bool:
    user_id = str(payload.get("user_id") or "")
    if not user_id:
        logger.error("Evaluator sign-up answer has no user_id; not mirrored")
        return False
    try:
        if mirror.sync_user(user_id):
            return True
    except Exception:
        logger.warning("Could not fetch new evaluator %s; saving the answer", user_id)
    try:
        saved = mirror.save(
            {
                "id": user_id,
                "email": payload.get("email"),
                "name": payload.get("name"),
                "role": "evaluator",
                "approval_status": payload.get("approval_status") or "pending",
                "profile_completed": True,
            },
            user_id=user_id,
        )
        return saved is not None
    except Exception:
        logger.exception("Could not mirror new evaluator %s", user_id)
        return False


def _pending_evaluator(mirror: AuthMirrorService, email: str) -> dict[str, Any] | None:
    for doc in mirror.firebase.query_collection("users", "email", "==", email):
        if doc.get("role") == "evaluator" and doc.get("approval_status") == "pending":
            return doc
    return None


def _request_email(body: bytes) -> str:
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        return ""
    email = data.get("email") if isinstance(data, dict) else None
    return str(email or "").strip().lower()


def _detail_code(payload: Any) -> str:
    detail = payload.get("detail") if isinstance(payload, dict) else None
    return str(detail.get("code") or "") if isinstance(detail, dict) else ""


def _outgoing_headers(request: Request) -> dict[str, str]:
    headers = {
        name: request.headers[name] for name in _FORWARDED_HEADERS if name in request.headers
    }
    authorization = request.headers.get("authorization")
    if not authorization:
        # Cookie-only browsers: hand over the session cookie when it holds an
        # auth service token (a Firebase session cookie is never sent on).
        cookie_token = request.cookies.get(AUTH_COOKIE_NAME)
        if cookie_token and is_auth_service_token(cookie_token):
            authorization = f"Bearer {cookie_token}"
    if authorization:
        headers["Authorization"] = authorization

    refresh = request.cookies.get(REFRESH_COOKIE_NAME)
    if refresh:
        headers["Cookie"] = f"{REFRESH_COOKIE_NAME}={refresh}"

    if request.client and request.client.host:
        forwarded_for = request.headers.get("x-forwarded-for")
        headers["X-Forwarded-For"] = (
            f"{forwarded_for}, {request.client.host}" if forwarded_for else request.client.host
        )
    return headers


def _copy_cookies(set_cookie_headers: list[str], response: Response) -> None:
    for header in set_cookie_headers:
        parsed: SimpleCookie = SimpleCookie()
        try:
            parsed.load(header)
        except CookieError:
            logger.warning("Skipping a Set-Cookie header the auth service sent")
            continue
        for name, morsel in parsed.items():
            set_forwarded_cookie(
                response,
                name,
                morsel.value,
                path=FORWARDED_COOKIE_PATH,
                max_age=_max_age(morsel["max-age"]),
                httponly=bool(morsel["httponly"]),
            )


def _max_age(value: str) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _json_body(forwarded: ForwardedResponse) -> Any:
    if "json" not in (forwarded.content_type or "") or not forwarded.body:
        return None
    try:
        return json.loads(forwarded.body)
    except ValueError:
        return None


def _error(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"detail": {"code": code, "message": message}},
    )
