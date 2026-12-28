"""
Verify access tokens issued by challazo-auth-service.

RS256, ``iss`` = AUTH_SERVICE_ISSUER. Keys come from
``AUTH_SERVICE_URL/.well-known/jwks.json`` and are cached; an unknown ``kid``
reloads the set (at most once every ``MIN_REFRESH_SECONDS``).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

import jwt

from app.services.auth_service_client import (
    AuthServiceClient,
    auth_service_enabled,
    auth_service_issuer,
)


logger = logging.getLogger(__name__)

MIN_REFRESH_SECONDS = 30
# The auth service and this server can disagree on the time by a few seconds
# (WSL drifts behind Windows locally), so iat/exp get this much slack.
CLOCK_LEEWAY_SECONDS = 60


class AuthServiceTokenError(Exception):
    """The token is not a valid auth service token."""


def is_auth_service_token(token: str) -> bool:
    """True when the unverified ``iss`` names the auth service."""
    try:
        claims = jwt.decode(token, options={"verify_signature": False})
    except jwt.PyJWTError:
        return False
    return claims.get("iss") == auth_service_issuer()


class AuthServiceTokenVerifier:
    def __init__(self, client: AuthServiceClient | None = None):
        self.client = client or AuthServiceClient()
        self._keys: dict[str, Any] = {}
        self._loaded_at = 0.0
        self._lock = threading.Lock()

    def verify(self, token: str) -> dict[str, Any]:
        if not auth_service_enabled():
            raise AuthServiceTokenError("The auth service is not set up on this server")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise AuthServiceTokenError(str(exc)) from exc
        if header.get("alg") != "RS256":
            raise AuthServiceTokenError("Unexpected token algorithm")

        key = self._key_for(header.get("kid"))
        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=["RS256"],
                issuer=auth_service_issuer(),
                leeway=CLOCK_LEEWAY_SECONDS,
                options={"require": ["exp", "iss", "sub"], "verify_aud": False},
            )
        except jwt.ExpiredSignatureError as exc:
            raise AuthServiceTokenError("Token has expired") from exc
        except jwt.PyJWTError as exc:
            raise AuthServiceTokenError(str(exc)) from exc
        return claims

    def _key_for(self, kid: str | None) -> Any:
        if not kid:
            raise AuthServiceTokenError("Token has no key id")
        key = self._keys.get(kid)
        if key is not None:
            return key
        with self._lock:
            key = self._keys.get(kid)
            if key is None and time.monotonic() - self._loaded_at >= MIN_REFRESH_SECONDS:
                self._reload()
                key = self._keys.get(kid)
        if key is None:
            raise AuthServiceTokenError("Unknown signing key")
        return key

    def _reload(self) -> None:
        self._loaded_at = time.monotonic()
        try:
            jwks = self.client.fetch_jwks()
        except Exception as exc:
            logger.warning("Could not load the auth service JWKS: %s", exc)
            return
        keys = {}
        for entry in jwks.get("keys", []):
            if not entry.get("kid"):
                continue
            try:
                keys[entry["kid"]] = jwt.PyJWK(entry, algorithm="RS256").key
            except jwt.PyJWTError as exc:
                logger.warning("Skipping JWKS key %s: %s", entry.get("kid"), exc)
        if keys:
            self._keys = keys


_verifier: AuthServiceTokenVerifier | None = None


def default_verifier() -> AuthServiceTokenVerifier:
    """One verifier per process, so the key cache is shared."""
    global _verifier
    if _verifier is None:
        _verifier = AuthServiceTokenVerifier()
    return _verifier
