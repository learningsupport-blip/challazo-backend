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
MIRROR_PATHS = frozenset(
    {"login", "register/complete", "student-profile/complete", "profile/complete"}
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

    if access_token and _token_role(access_token) != "student":
        # Staff accounts of the auth service (its Super Admin, for example)
        # would be refused on every other call, so don't start a session.
        logger.info("Refused a non-student auth service session on /auth/%s", path)
        refresh = _issued_refresh_token(forwarded.set_cookies) or request.cookies.get(
            REFRESH_COOKIE_NAME
        )
        if refresh:
            await run_sync(_end_auth_service_session, client, refresh)
        refused = _error(
            403,
            "AUTH_SERVICE_STUDENTS_ONLY",
            "This account can't sign in to Challazo yet.",
        )
        clear_session_cookies(refused)
        clear_forwarded_cookie(refused, REFRESH_COOKIE_NAME, path=FORWARDED_COOKIE_PATH)
        clear_forwarded_cookie(refused, REFRESH_COOKIE_NAME, path=OLD_REFRESH_COOKIE_PATH)
        return refused

    if access_token and path.strip("/") in MIRROR_PATHS:
        await run_sync(_mirror_after_auth, mirror, payload, access_token)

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


def _issued_refresh_token(set_cookie_headers: list[str]) -> str | None:
    """The refresh token the auth service just set, if it set one."""
    for header in set_cookie_headers:
        parsed: SimpleCookie = SimpleCookie()
        try:
            parsed.load(header)
        except CookieError:
            continue
        morsel = parsed.get(REFRESH_COOKIE_NAME)
        if morsel is not None and morsel.value:
            return morsel.value
    return None


def _end_auth_service_session(client: AuthServiceClient, refresh_token: str) -> None:
    """Log the refused session out on the auth service. A failure is only logged."""
    try:
        result = client.forward(
            "POST",
            "/auth/logout",
            headers={"Cookie": f"{REFRESH_COOKIE_NAME}={refresh_token}"},
        )
        if result.status_code >= 300:
            logger.warning("Auth service logout answered %s", result.status_code)
    except Exception:
        logger.warning("Auth service logout failed", exc_info=True)


def _token_role(access_token: str) -> str | None:
    """``role`` claim of a token the auth service just issued. None when unreadable."""
    try:
        claims = jwt.decode(access_token, options={"verify_signature": False})
    except jwt.PyJWTError:
        return None
    role = claims.get("role")
    return role if isinstance(role, str) else None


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
