"""Who may see a hackathon on the student dashboard and submit to it.

Order for a student:

1. Product rule: ``all_products``, or the student's ``product_id`` is in
   ``product_ids``.
2. Campus rule (universities and batches): only for NIAT-category students.
   Students on a NON_NIAT or GENERAL product skip it.

A hackathon whose stored visibility predates the product rule (no
``all_products`` key) is checked exactly as before: the campus rule applies to
every student. Saving visibility again moves it to the order above.
"""

from __future__ import annotations

from typing import Any

# Kept as literals so this util has no service import.
_CAMPUS_FREE_CATEGORIES = frozenset({"NON_NIAT", "GENERAL"})


def _id_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    seen: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.append(text)
    return seen


def _flag(raw: dict[str, Any], key: str) -> bool:
    value = raw.get(key)
    return True if value is None else bool(value)


def normalize_visibility(hackathon: dict[str, Any] | None) -> dict[str, Any]:
    """
    Stored rule, with a default of every product, university, and batch.

    Hackathons saved before this setting existed stay visible to every student.
    """
    raw = (hackathon or {}).get("visibility")
    if not isinstance(raw, dict):
        raw = {}
    universities_open = _flag(raw, "all_universities")
    batches_open = _flag(raw, "all_batches")
    products_open = _flag(raw, "all_products")
    return {
        "all_universities": universities_open,
        "all_batches": batches_open,
        "all_products": products_open,
        "university_ids": [] if universities_open else _id_list(raw.get("university_ids")),
        "batch_ids": [] if batches_open else _id_list(raw.get("batch_ids")),
        "product_ids": [] if products_open else _id_list(raw.get("product_ids")),
    }


def has_product_rule(hackathon: dict[str, Any] | None) -> bool:
    """True once visibility was saved with the product fields (Signup V2 or later)."""
    raw = (hackathon or {}).get("visibility")
    return isinstance(raw, dict) and "all_products" in raw


def _campus_ok(rule: dict[str, Any], university_id: str | None, batch_id: str | None) -> bool:
    if rule["all_universities"] and rule["all_batches"]:
        return True
    university = str(university_id or "").strip()
    batch = str(batch_id or "").strip()
    university_ok = rule["all_universities"] or university in rule["university_ids"]
    batch_ok = rule["all_batches"] or batch in rule["batch_ids"]
    return university_ok and batch_ok


def student_can_see(
    hackathon: dict[str, Any] | None,
    university_id: str | None,
    batch_id: str | None,
    product_id: str | None = None,
    product_category: str | None = None,
) -> bool:
    """True when this student passes the product rule, then (NIAT only) the campus rule."""
    rule = normalize_visibility(hackathon)
    if not has_product_rule(hackathon):
        # Saved before products existed: unchanged behaviour for everyone.
        return _campus_ok(rule, university_id, batch_id)
    if not rule["all_products"]:
        if str(product_id or "").strip() not in rule["product_ids"]:
            return False
    category = str(product_category or "").strip().upper()
    if category in _CAMPUS_FREE_CATEGORIES:
        return True
    # NIAT students, and older students with no product, keep the campus rule.
    return _campus_ok(rule, university_id, batch_id)


def profile_can_see(hackathon: dict[str, Any] | None, profile: dict[str, Any] | None) -> bool:
    """``student_can_see`` for a stored user document."""
    profile = profile or {}
    return student_can_see(
        hackathon,
        profile.get("university_id"),
        profile.get("batch_id"),
        profile.get("product_id"),
        profile.get("product_category"),
    )


def visible_to_viewer(hackathon: dict[str, Any] | None, viewer: Any | None) -> bool:
    """
    Anonymous visitors only see a hackathon open to every product, university, and batch.

    Students see it when their profile matches. Staff always see it.
    """
    if viewer is None:
        rule = normalize_visibility(hackathon)
        return bool(rule["all_universities"] and rule["all_batches"] and rule["all_products"])
    if getattr(viewer, "role", None) != "student":
        return True
    return student_can_see(
        hackathon,
        getattr(viewer, "university_id", None),
        getattr(viewer, "batch_id", None),
        getattr(viewer, "product_id", None),
        getattr(viewer, "product_category", None),
    )
