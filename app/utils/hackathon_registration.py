"""Who may register for a hackathon.

1. Product: the hackathon's ``visibility.all_products``, or the student's
   ``product_id`` in ``visibility.product_ids``. Same fields as visibility.
2. Campus: a NIAT student must be on one of ``eligible_university_ids`` when
   that list is set.
3. Batch: a NIAT student must be in one of ``eligible_batch_ids`` when set.

NON_NIAT and GENERAL students skip 2 and 3. A student with no product
(not migrated yet) is checked like NIAT, as visibility does.

Hackathons saved before registration existed have no fields, so
``registration_required`` reads as false and nothing changes for them.
``max_registrations`` is a positive cap, or None for no limit.
"""

from __future__ import annotations

from typing import Any

from app.utils.hackathon_visibility import normalize_visibility

PRODUCT_NOT_ELIGIBLE = "PRODUCT_NOT_ELIGIBLE"
CAMPUS_NOT_ELIGIBLE = "CAMPUS_NOT_ELIGIBLE"
BATCH_NOT_ELIGIBLE = "BATCH_NOT_ELIGIBLE"

_CAMPUS_FREE_CATEGORIES = frozenset({"NON_NIAT", "GENERAL"})


def _ids(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def max_registrations(value: Any) -> int | None:
    """A positive whole number, else None (no limit)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return int(value)


def registration_settings(hackathon: dict[str, Any] | None) -> dict[str, Any]:
    data = hackathon or {}
    return {
        "registration_required": bool(data.get("registration_required", False)),
        "eligible_university_ids": _ids(data.get("eligible_university_ids")),
        "eligible_batch_ids": _ids(data.get("eligible_batch_ids")),
        "max_registrations": max_registrations(data.get("max_registrations")),
    }


def ineligible_reason(
    hackathon: dict[str, Any] | None,
    *,
    university_id: str | None,
    batch_id: str | None,
    product_id: str | None,
    product_category: str | None,
) -> str | None:
    """None when the student may register, otherwise the reason code."""
    rule = normalize_visibility(hackathon)
    if not rule["all_products"] and str(product_id or "").strip() not in rule["product_ids"]:
        return PRODUCT_NOT_ELIGIBLE

    if str(product_category or "").strip().upper() in _CAMPUS_FREE_CATEGORIES:
        return None

    settings = registration_settings(hackathon)
    universities = settings["eligible_university_ids"]
    if universities and str(university_id or "").strip() not in universities:
        return CAMPUS_NOT_ELIGIBLE
    batches = settings["eligible_batch_ids"]
    if batches and str(batch_id or "").strip() not in batches:
        return BATCH_NOT_ELIGIBLE
    return None


def profile_ineligible_reason(
    hackathon: dict[str, Any] | None, profile: dict[str, Any] | None
) -> str | None:
    """``ineligible_reason`` for a stored user document."""
    profile = profile or {}
    return ineligible_reason(
        hackathon,
        university_id=profile.get("university_id"),
        batch_id=profile.get("batch_id"),
        product_id=profile.get("product_id"),
        product_category=profile.get("product_category"),
    )
