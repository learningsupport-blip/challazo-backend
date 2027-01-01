"""
Firestore copy of auth service users.

The rest of the backend reads ``users/{id}``, so an auth service user gets a
document there with the same id (``legacy_uid`` for a user migrated from
Firebase). Students follow the auth service. For staff (any other role) Firestore owns
the doc: it is filled once, when it is created. The one exception is the staff
first-login profile, which is done on the auth service and copied here once.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from app.exceptions import InfrastructureError, NotFoundError
from app.services.auth_service_client import AuthServiceClient
from app.services.firebase import FirebaseService
from app.utils.phone import ten_digit_mobile
from app.utils.time import now_ist_iso


logger = logging.getLogger(__name__)

USERS = "users"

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
        existing = self.firebase.get_document(USERS, user_id)
        if existing and not self._is_stale(existing, claims):
            if awaits_staff_profile(existing):
                return self._pick_up_staff_profile(existing, auth_id, user_id)
            return existing

        remote = self.client.fetch_user(auth_id)
        if not remote:
            if existing:
                return existing
            raise NotFoundError("User not found in database")
        saved = self.save(remote, existing=existing, user_id=user_id)
        if saved is None:
            raise NotFoundError("User not found in database")
        return saved

    def _pick_up_staff_profile(
        self, existing: dict[str, Any], auth_id: str, user_id: str
    ) -> dict[str, Any]:
        """
        The staff first-login profile is filled in on the auth service. Until
        Firestore has it, ask the auth service on each request, so the request
        right after the profile is done already sees it.
        """
        try:
            remote = self.client.fetch_user(auth_id)
        except InfrastructureError as exc:
            logger.warning("Could not check the staff profile for %s: %s", user_id, exc)
            return existing
        if not remote:
            return existing
        return self.save(remote, existing=existing, user_id=user_id) or existing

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
        Write ``users/{id}`` from an auth service user.

        ``user_id`` is the Challazo id (``legacy_uid`` for a migrated user).
        Without it, the ``legacy_uid`` that ``GET /internal/users/{id}``
        returns is used, then the auth service id.

        A student's doc is created or updated. A staff doc (any other role)
        gets its fields only when it is created; Firestore owns them after that.
        """
        user_id = user_id or str(remote.get("legacy_uid") or remote.get("id") or "")
        if not user_id:
            logger.info("Not mirroring an auth service user without an id")
            return None
        if existing is None:
            existing = self.firebase.get_document(USERS, user_id)

        now = now_ist_iso()
        staff = is_staff(remote) or (existing is not None and is_staff(existing))
        if existing and staff:
            # Firestore owns staff data (role, custom role, approval, profile).
            # Only note that the user was seen, and copy the first-login
            # profile once the auth service has it.
            seen: dict[str, Any] = {"auth_synced_at": int(time.time())}
            if awaits_staff_profile(existing) and remote.get("profile_completed") is True:
                seen.update(staff_profile_fields(remote))
                seen["updated_at"] = now
            self.firebase.update_document(USERS, user_id, seen)
            return {**existing, **seen, "id": user_id}
        if existing:
            fields = mirror_fields(remote)
            fields["updated_at"] = now
            self.firebase.update_document(USERS, user_id, fields)
            return {**existing, **fields, "id": user_id}

        if staff:
            fields = staff_mirror_fields(remote)
        else:
            fields = mirror_fields(remote)
        fields["updated_at"] = now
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
        # Firestore owns a staff user's role and profile: the token can't make
        # that doc stale.
        staff = is_staff(doc) or is_staff(claims)
        claims = with_plain_ids(claims)
        for name in _CLAIM_FIELDS:
            if staff and name == "role":
                continue
            if (claims.get(name) or None) != (doc.get(name) or None):
                return True
        if "profile_completed" in claims and not staff:
            return bool(claims["profile_completed"]) != (doc.get("profile_completed") is not False)
        return False


def is_staff(user: dict[str, Any]) -> bool:
    """Any role but student: super_admin, admin, custom or evaluator."""
    role = user.get("role")
    return bool(role) and role != "student"


def awaits_staff_profile(doc: dict[str, Any]) -> bool:
    """An admin or custom-role user who has not finished the first-login profile."""
    return doc.get("role") in ("admin", "custom") and doc.get("profile_completed") is False


def staff_profile_fields(remote: dict[str, Any]) -> dict[str, Any]:
    """What the staff first-login profile on the auth service sets."""
    return {
        "employee_id": remote.get("employee_id") or None,
        "mobile_no": _plus_91(remote),
        "email_verified": bool(remote.get("email_verified")),
        "phone_verified": bool(remote.get("phone_verified")),
        "profile_completed": True,
    }


def _names(remote: dict[str, Any]) -> dict[str, str]:
    first_name = str(remote.get("first_name") or "").strip()
    last_name = str(remote.get("last_name") or "").strip()
    name = str(remote.get("name") or "").strip() or f"{first_name} {last_name}".strip()
    return {
        "email": str(remote.get("email") or "").strip().lower(),
        "name": name,
        "first_name": first_name,
        "last_name": last_name,
    }


def _plus_91(remote: dict[str, Any]) -> str | None:
    """The auth service's 10-digit mobile in the +91 form Firestore keeps."""
    mobile = ten_digit_mobile(remote.get("mobile_number") or remote.get("mobile_no"))
    return f"+91{mobile}" if mobile else None


def staff_mirror_fields(remote: dict[str, Any]) -> dict[str, Any]:
    """
    A new ``users`` doc for staff or an evaluator from the auth service.

    Written once, when the doc is created; after that Firestore owns these
    fields. The same shape as a staff user made in Challazo (``mobile_no`` in
    +91 form, ``custom_role_id`` only for custom roles).
    """
    role = str(remote.get("role") or "")
    fields: dict[str, Any] = {
        **_names(remote),
        "role": role,
        "custom_role_id": (remote.get("custom_role_id") or None) if role == "custom" else None,
        "employee_id": remote.get("employee_id") or None,
        "mobile_no": _plus_91(remote),
        "email_verified": bool(remote.get("email_verified")),
        "phone_verified": bool(remote.get("phone_verified")),
        "profile_completed": remote.get("profile_completed") is not False,
        "auth_synced_at": int(time.time()),
    }
    if role == "evaluator":
        fields["approval_status"] = remote.get("approval_status") or "pending"
    return fields


def mirror_fields(remote: dict[str, Any]) -> dict[str, Any]:
    return {
        **_names(remote),
        "role": "student",
        "product_id": plain_id(remote.get("product_id")),
        "product_category": remote.get("product_category"),
        "university_id": plain_id(remote.get("university_id")),
        "batch_id": plain_id(remote.get("batch_id")),
        "niat_id": remote.get("niat_id"),
        "mobile_no": _plus_91(remote),
        "profile_completed": remote.get("profile_completed") is not False,
        "approval_status": remote.get("approval_status") or "approved",
        "auth_synced_at": int(time.time()),
    }
