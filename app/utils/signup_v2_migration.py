"""
Signup V2 data migration: put existing students on a product.

Students registered with the V1 form already have campus, batch, IDs, and
mobile, so they are marked ``profile_completed: true``:

- ``college_type`` "NIAT"     -> the "NIAT" product
- ``college_type`` "Non NIAT" -> the product named by ``non_niat_product``
  (default "NxtWave Academy")

A student without ``college_type`` takes it from their university. Students
that still cannot be placed are skipped and listed. Students that already have
a ``product_id`` are left alone, so the migration can be run again safely.

Dry run by default: nothing is written unless ``apply`` is true.
Run it with ``python scripts/migrate_signup_v2.py``.
"""

from __future__ import annotations

from typing import Any

from app.models.product_model import PRODUCT_CATEGORY_NIAT, PRODUCT_CATEGORY_NON_NIAT
from app.models.university_model import COLLEGE_TYPE_NIAT, COLLEGE_TYPE_NON_NIAT
from app.services.firebase import FirebaseService
from app.services.product_service import DEFAULT_PRODUCTS, ProductService

NIAT_PRODUCT_NAME = "NIAT"
DEFAULT_NON_NIAT_PRODUCT = "NxtWave Academy"


class MigrationError(ValueError):
    """The chosen products cannot be used; nothing was written."""


def _college_type(student: dict[str, Any], universities: dict[str, dict[str, Any]]) -> str | None:
    stored = student.get("college_type")
    if stored in (COLLEGE_TYPE_NIAT, COLLEGE_TYPE_NON_NIAT):
        return str(stored)
    university = universities.get(str(student.get("university_id") or ""))
    if university is None:
        return None
    # Same default as the catalogue: a university without a type is NIAT.
    if university.get("college_type") == COLLEGE_TYPE_NON_NIAT:
        return COLLEGE_TYPE_NON_NIAT
    return COLLEGE_TYPE_NIAT


def _resolve_product(
    products: ProductService, name: str, category: str, *, apply: bool
) -> dict[str, Any]:
    product = products.find_by_name(name)
    if product is None:
        is_default = any(seed["name"].casefold() == name.casefold() for seed in DEFAULT_PRODUCTS)
        if not is_default:
            raise MigrationError(f"Product not found: {name}")
        if apply:
            products.seed_defaults()
            product = products.find_by_name(name)
        if product is None:
            # Dry run: the startup seeder (or --apply) creates it.
            return {"id": f"<new {name}>", "name": name, "category": category}
    if product["category"] != category:
        raise MigrationError(
            f"Product {product['name']!r} is {product['category']}, expected {category}"
        )
    return product


def migrate_students(
    firebase: FirebaseService,
    *,
    apply: bool = False,
    non_niat_product: str = DEFAULT_NON_NIAT_PRODUCT,
) -> dict[str, Any]:
    """Place every product-less student on a product. Returns the counts."""
    products = ProductService(firebase=firebase)
    niat = _resolve_product(products, NIAT_PRODUCT_NAME, PRODUCT_CATEGORY_NIAT, apply=apply)
    non_niat = _resolve_product(
        products, non_niat_product, PRODUCT_CATEGORY_NON_NIAT, apply=apply
    )
    universities = {
        str(item.get("id")): item for item in firebase.get_collection("universities")
    }

    result: dict[str, Any] = {
        "applied": apply,
        "students": 0,
        "already_on_a_product": 0,
        "to_niat": 0,
        "to_non_niat": 0,
        "non_niat_product": non_niat["name"],
        "skipped": [],
    }
    for student in firebase.query_collection("users", "role", "==", "student"):
        result["students"] += 1
        user_id = str(student.get("id") or "")
        if student.get("product_id"):
            result["already_on_a_product"] += 1
            continue
        college_type = _college_type(student, universities)
        if college_type == COLLEGE_TYPE_NIAT:
            product, counter = niat, "to_niat"
        elif college_type == COLLEGE_TYPE_NON_NIAT:
            product, counter = non_niat, "to_non_niat"
        else:
            result["skipped"].append(user_id)
            continue
        result[counter] += 1
        if apply and user_id:
            firebase.update_document(
                "users",
                user_id,
                {
                    "product_id": product["id"],
                    "product_name": product["name"],
                    "product_category": product["category"],
                    "is_nxtwave_student": True,
                    "profile_completed": True,
                },
            )
    return result


def format_report(result: dict[str, Any]) -> str:
    verb = "Updated" if result["applied"] else "Would update"
    lines = [
        "Signup V2 migration " + ("(APPLIED)" if result["applied"] else "(dry run)"),
        f"Students found:            {result['students']}",
        f"Already on a product:      {result['already_on_a_product']}",
        f"{verb} -> NIAT:       {result['to_niat']}",
        f"{verb} -> {result['non_niat_product']}: {result['to_non_niat']}",
        f"Skipped (no college type): {len(result['skipped'])}",
    ]
    if result["skipped"]:
        lines.append("Skipped user ids: " + ", ".join(result["skipped"]))
    if not result["applied"]:
        lines.append("Nothing was written. Run again with --apply to save these changes.")
    return "\n".join(lines)
