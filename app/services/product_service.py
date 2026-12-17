"""
Product catalogue (``products`` collection), managed by admins.

Rules:
- Exactly one GENERAL product. Sign-up puts non-NxtWave students on it.
- ``associate_all_niat_campuses`` is allowed only on a NIAT product.
- A product that students use cannot be deleted (deactivate it instead) and
  cannot change category, because the category is copied onto each student.
"""

from __future__ import annotations

import logging
from typing import Any, cast

from app.exceptions import BadRequestError, ConflictError, NotFoundError
from app.models.product_model import (
    PRODUCT_CATEGORIES,
    PRODUCT_CATEGORY_GENERAL,
    PRODUCT_CATEGORY_NIAT,
    ProductCategory,
    ProductCreateRequest,
    ProductUpdateRequest,
)
from app.services.auth_service_client import AuthServiceClient
from app.services.firebase import FirebaseService
from app.utils.ids import new_id
from app.utils.time import now_ist_iso


logger = logging.getLogger(__name__)

PRODUCTS = "products"

# Seeded on startup when no product with that name exists (case ignored).
DEFAULT_PRODUCTS: tuple[dict[str, Any], ...] = (
    {"name": "NIAT", "category": "NIAT", "associate_all_niat_campuses": True},
    {"name": "NxtWave Academy", "category": "NON_NIAT", "associate_all_niat_campuses": False},
    {"name": "NxtWave Launchpad", "category": "NON_NIAT", "associate_all_niat_campuses": False},
    {"name": "General", "category": "GENERAL", "associate_all_niat_campuses": False},
)


def normalize_product_category(value: Any) -> ProductCategory | None:
    """Stored category, or None for an unknown value."""
    text = str(value or "").strip().upper()
    return cast(ProductCategory, text) if text in PRODUCT_CATEGORIES else None


class ProductService:
    collection = PRODUCTS

    def __init__(
        self,
        firebase: FirebaseService | None = None,
        catalog: AuthServiceClient | None = None,
    ):
        self.firebase = firebase or FirebaseService()
        # Products are managed here; the auth service gets a copy.
        self.catalog = catalog or AuthServiceClient()

    # ----- reads -----------------------------------------------------------

    def list_products(self) -> list[dict[str, Any]]:
        """Every product, active first, then by name."""
        items = [
            self._to_item(doc.get("id", ""), doc) for doc in self.firebase.get_collection(PRODUCTS)
        ]
        items = [item for item in items if item["id"] and item["category"]]
        items.sort(key=lambda item: (not item["is_active"], item["name"].casefold()))
        return items

    def list_signup_products(self) -> list[dict[str, Any]]:
        """Active products a student can pick on sign-up (GENERAL is never offered)."""
        return [
            item
            for item in self.list_products()
            if item["is_active"] and item["category"] != PRODUCT_CATEGORY_GENERAL
        ]

    def get_product(self, product_id: str) -> dict[str, Any] | None:
        cleaned = str(product_id or "").strip()
        if not cleaned or "/" in cleaned:
            return None
        doc = self.firebase.get_document(PRODUCTS, cleaned)
        if not doc:
            return None
        item = self._to_item(cleaned, doc)
        return item if item["category"] else None

    def require_product(self, product_id: str) -> dict[str, Any]:
        product = self.get_product(product_id)
        if not product:
            raise NotFoundError("Product not found", code="PRODUCT_NOT_FOUND")
        return product

    def require_signup_product(self, product_id: str | None) -> dict[str, Any]:
        """The product a NxtWave student picked: must exist, be active, not GENERAL."""
        if not str(product_id or "").strip():
            raise BadRequestError("Select your product", code="PRODUCT_ID_REQUIRED")
        product = self.require_product(str(product_id))
        if product["category"] == PRODUCT_CATEGORY_GENERAL:
            raise BadRequestError(
                "This product cannot be selected at sign-up",
                code="PRODUCT_NOT_SELECTABLE",
            )
        if not product["is_active"]:
            raise BadRequestError(
                "This product is not available for sign-up",
                code="PRODUCT_INACTIVE",
            )
        return product

    def require_general_product(self) -> dict[str, Any]:
        """The GENERAL product non-NxtWave students are placed on."""
        for item in self.list_products():
            if item["category"] == PRODUCT_CATEGORY_GENERAL:
                return item
        raise NotFoundError(
            "The General product is missing. Ask an administrator to create it.",
            code="GENERAL_PRODUCT_MISSING",
        )

    def find_by_name(self, name: str) -> dict[str, Any] | None:
        key = str(name or "").strip().casefold()
        for item in self.list_products():
            if item["name"].casefold() == key:
                return item
        return None

    def count_users(self, product_id: str) -> int:
        return len(self.firebase.query_collection("users", "product_id", "==", product_id))

    # ----- writes ----------------------------------------------------------

    def create_product(self, request: ProductCreateRequest, created_by: str = "") -> dict[str, Any]:
        self._assert_name_unique(request.name)
        self._assert_associate_rule(request.category, request.associate_all_niat_campuses)
        if request.category == PRODUCT_CATEGORY_GENERAL:
            self._assert_no_other_general()
        product_id = new_id()
        now = now_ist_iso()
        document = {
            "name": request.name,
            "category": request.category,
            "associate_all_niat_campuses": request.associate_all_niat_campuses,
            "profile_verification_enabled": request.profile_verification_enabled,
            "is_active": request.is_active,
            "created_by": created_by,
            "created_at": now,
            "updated_at": now,
        }
        self.firebase.set_document(PRODUCTS, product_id, document)
        item = self._to_item(product_id, document)
        self.catalog.push_catalog_item(PRODUCTS, item)
        return item

    def update_product(self, product_id: str, request: ProductUpdateRequest) -> dict[str, Any]:
        existing = self.require_product(product_id)
        fields = request.model_dump(exclude_unset=True, exclude_none=True)
        if not fields:
            return existing

        name = fields.get("name", existing["name"])
        category = fields.get("category", existing["category"])
        associate_all = fields.get(
            "associate_all_niat_campuses", existing["associate_all_niat_campuses"]
        )
        is_active = fields.get("is_active", existing["is_active"])

        if "name" in fields:
            self._assert_name_unique(name, exclude_id=product_id)
        if category != existing["category"]:
            if self.count_users(product_id):
                raise ConflictError(
                    "Students already use this product, so its category cannot change",
                    code="PRODUCT_HAS_USERS",
                )
            if existing["category"] == PRODUCT_CATEGORY_GENERAL:
                raise ConflictError(
                    "The General product must stay General",
                    code="GENERAL_PRODUCT_LOCKED",
                )
            if category == PRODUCT_CATEGORY_GENERAL:
                self._assert_no_other_general(exclude_id=product_id)
            # Leaving NIAT clears the flag unless the admin explicitly sent it.
            if category != PRODUCT_CATEGORY_NIAT and "associate_all_niat_campuses" not in fields:
                associate_all = False
                fields["associate_all_niat_campuses"] = False
        self._assert_associate_rule(category, associate_all)
        if existing["category"] == PRODUCT_CATEGORY_GENERAL and not is_active:
            raise ConflictError(
                "The General product cannot be deactivated",
                code="GENERAL_PRODUCT_LOCKED",
            )

        fields["updated_at"] = now_ist_iso()
        self.firebase.update_document(PRODUCTS, product_id, fields)
        updated = self.require_product(product_id)
        self.catalog.push_catalog_item(PRODUCTS, updated)
        return updated

    def delete_product(self, product_id: str) -> None:
        product = self.require_product(product_id)
        if product["category"] == PRODUCT_CATEGORY_GENERAL:
            raise ConflictError(
                "The General product cannot be deleted",
                code="GENERAL_PRODUCT_LOCKED",
            )
        if self.count_users(product_id):
            raise ConflictError(
                "Students are registered on this product. Deactivate it instead of deleting.",
                code="PRODUCT_HAS_USERS",
            )
        self.firebase.delete_document(PRODUCTS, product_id)
        self.catalog.remove_catalog_item(PRODUCTS, product_id)

    def seed_defaults(self) -> list[str]:
        """Create the default products that are missing (by name). Returns created names."""
        created: list[str] = []
        for seed in DEFAULT_PRODUCTS:
            if self.find_by_name(seed["name"]):
                continue
            if seed["category"] == PRODUCT_CATEGORY_GENERAL and any(
                item["category"] == PRODUCT_CATEGORY_GENERAL for item in self.list_products()
            ):
                # An admin already runs a GENERAL product under another name.
                continue
            self.create_product(
                ProductCreateRequest(
                    name=seed["name"],
                    category=seed["category"],
                    associate_all_niat_campuses=seed["associate_all_niat_campuses"],
                    profile_verification_enabled=False,
                    is_active=True,
                ),
                created_by="seeder",
            )
            created.append(seed["name"])
        return created

    # ----- helpers ---------------------------------------------------------

    def _assert_name_unique(self, name: str, exclude_id: str | None = None) -> None:
        match = self.find_by_name(name)
        if match and match["id"] != exclude_id:
            raise ConflictError("A product with this name already exists", code="PRODUCT_EXISTS")

    def _assert_no_other_general(self, exclude_id: str | None = None) -> None:
        for item in self.list_products():
            if item["category"] == PRODUCT_CATEGORY_GENERAL and item["id"] != exclude_id:
                raise ConflictError(
                    "Only one General product can exist",
                    code="GENERAL_PRODUCT_EXISTS",
                )

    @staticmethod
    def _assert_associate_rule(category: str, associate_all: bool) -> None:
        if associate_all and category != PRODUCT_CATEGORY_NIAT:
            raise BadRequestError(
                "Associate all NIAT campuses is allowed only for NIAT products",
                code="ASSOCIATE_ALL_NIAT_ONLY",
            )

    @staticmethod
    def _to_item(product_id: str, document: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(product_id or ""),
            "name": str(document.get("name") or "").strip(),
            "category": normalize_product_category(document.get("category")),
            "associate_all_niat_campuses": bool(document.get("associate_all_niat_campuses")),
            "profile_verification_enabled": bool(document.get("profile_verification_enabled")),
            "is_active": document.get("is_active") is not False,
            "created_at": document.get("created_at"),
            "updated_at": document.get("updated_at"),
        }
