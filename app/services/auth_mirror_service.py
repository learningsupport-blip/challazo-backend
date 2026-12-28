"""
Firestore copy of auth service users.

The rest of the backend reads ``users/{id}``, so an auth service student gets
a document there with the same id and ``auth_source = "auth_service"``.
Students only for now.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from app.exceptions import ForbiddenError, NotFoundError
from app.services.auth_service_client import AuthServiceClient
from app.services.firebase import FirebaseService
from app.utils.time import now_ist_iso


logger = logging.getLogger(__name__)

USERS = "users"
AUTH_SOURCE = "auth_service"

# Token claims that are also stored on the mirror. A difference means the
# mirror is out of date.
_CLAIM_FIELDS = ("role", "product_id", "product_category", "university_id", "batch_id")

# The auth service sends these as hyphenated UUIDs; Challazo ids are the same
# 32 hex characters without hyphens.
CATALOG_ID_FIELDS = ("product_id", "university_id", "batch_id")


def plain_id(value: Any) -> Any:
    """``faaea390-0f34-...`` -> ``faaea3900f34...``. Anything that is not a string is kept."""
    if isinstance(value, str):
        return value.replace("-", "")
    return value


def with_plain_ids(data: dict[str, Any]) -> dict[str, Any]:
    """A copy of ``data`` with the catalog ids in Challazo's form."""
    return {**data, **{name: plain_id(data[name]) for name in CATALOG_ID_FIELDS if name in data}}


def challazo_user_id(claims: dict[str, Any]) -> str:
    """
    The user's id in Challazo for an auth service token.

    A user migrated from Firebase carries ``legacy_uid``: their old Firebase
    uid, which is still their ``users/{id}`` document and the id on all their
    data. Everyone else is known by the auth service id (``sub``).
    """
    return str(claims.get("legacy_uid") or claims.get("sub") or "")


class AuthMirrorService:
    def __init__(
        self,
        firebase: FirebaseService | None = None,
        client: AuthServiceClient | None = None,
    ):
        self.firebase = firebase or FirebaseService()
        self.client = client or AuthServiceClient()

    def ensure_user(self, claims: dict[str, Any]) -> dict[str, Any]:
        """The mirror for a verified access token, refreshed when it is missing or stale."""
        user_id = challazo_user_id(claims)
        auth_id = str(claims.get("sub") or "")
        if claims.get("role") != "student":
            raise ForbiddenError(
                "Only student accounts can use the auth service for now",
                code="AUTH_SERVICE_STUDENTS_ONLY",
            )
        existing = self.firebase.get_document(USERS, user_id)
        if existing and existing.get("auth_source") != AUTH_SOURCE:
            # A Firebase account already owns this id. Never overwrite it.
            return existing
        if existing and not self._is_stale(existing, claims):
            return existing

        remote = self.client.fetch_user(auth_id)
        if not remote:
            if existing:
                return existing
            raise NotFoundError("User not found in database")
        saved = self.save(remote, existing=existing, user_id=user_id)
        if saved is None:
            raise ForbiddenError(
                "Only student accounts can use the auth service for now",
                code="AUTH_SERVICE_STUDENTS_ONLY",
            )
        return saved

    def sync_user(self, auth_id: str, *, user_id: str | None = None) -> dict[str, Any] | None:
        """Fetch one user from the auth service and mirror it (as ``user_id`` when given)."""
        remote = self.client.fetch_user(auth_id)
        if not remote:
            return None
        return self.save(remote, user_id=user_id)

    def save(
        self,
        remote: dict[str, Any],
        *,
        existing: dict[str, Any] | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any] | None:
        """
        Write ``users/{id}`` from an auth service user. Non-students are skipped.

        ``user_id`` is the Challazo id (``legacy_uid`` for a migrated user).
        Without it, the ``legacy_uid`` that ``GET /internal/users/{id}``
        returns is used, then the auth service id.
        """
        user_id = user_id or str(remote.get("legacy_uid") or remote.get("id") or "")
        if not user_id or remote.get("role") != "student":
            logger.info("Not mirroring auth service user %s (role %s)", user_id, remote.get("role"))
            return None
        if existing is None:
            existing = self.firebase.get_document(USERS, user_id)
        if existing and existing.get("auth_source") != AUTH_SOURCE:
            logger.warning("users/%s belongs to a Firebase account. Not mirroring.", user_id)
            return existing

        fields = mirror_fields(remote)
        now = now_ist_iso()
        fields["updated_at"] = now
        if existing:
            self.firebase.update_document(USERS, user_id, fields)
            return {**existing, **fields, "id": user_id}
        fields["created_at"] = remote.get("created_at") or now
        self.firebase.set_document(USERS, user_id, fields)
        return {**fields, "id": user_id}

    @staticmethod
    def _is_stale(doc: dict[str, Any], claims: dict[str, Any]) -> bool:
        synced_at = doc.get("auth_synced_at") or 0
        issued_at = claims.get("iat") or 0
        if issued_at and synced_at and issued_at < synced_at:
            # Token is older than the last sync; the mirror already knows better.
            return False
        claims = with_plain_ids(claims)
        for name in _CLAIM_FIELDS:
            if (claims.get(name) or None) != (doc.get(name) or None):
                return True
        if "profile_completed" in claims:
            return bool(claims["profile_completed"]) != (doc.get("profile_completed") is not False)
        return False


def mirror_fields(remote: dict[str, Any]) -> dict[str, Any]:
    first_name = str(remote.get("first_name") or "").strip()
    last_name = str(remote.get("last_name") or "").strip()
    name = str(remote.get("name") or "").strip() or f"{first_name} {last_name}".strip()
    return {
        "email": str(remote.get("email") or "").strip().lower(),
        "name": name,
        "first_name": first_name,
        "last_name": last_name,
        "role": "student",
        "product_id": plain_id(remote.get("product_id")),
        "product_category": remote.get("product_category"),
        "university_id": plain_id(remote.get("university_id")),
        "batch_id": plain_id(remote.get("batch_id")),
        "niat_id": remote.get("niat_id"),
        "mobile_number": remote.get("mobile_no"),
        "profile_completed": remote.get("profile_completed") is not False,
        "approval_status": remote.get("approval_status") or "approved",
        "auth_source": AUTH_SOURCE,
        "auth_synced_at": int(time.time()),
    }
