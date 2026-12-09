"""In-memory Firebase shared by the Signup V2 tests (same shape as the other test fakes)."""

from __future__ import annotations

import threading
from typing import Any

from app.models.product_model import ProductCreateRequest
from app.services.product_service import ProductService


class FakeFirebase:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], dict] = {}
        self.deleted_users: list[str] = []
        self.created: list[dict] = []
        self.phone_token_payload = {"uid": "temp-phone-uid", "phone_number": "+919876543210"}
        self._txn_lock = threading.Lock()

    # One transaction at a time, which is what Firestore guarantees for the
    # documents a transaction reads and writes.
    def run_transaction(self, callback):
        with self._txn_lock:
            return callback(None)

    def txn_get(self, transaction, collection, document_id):
        return self.get_document(collection, document_id)

    def txn_set(self, transaction, collection, document_id, data):
        self.set_document(collection, document_id, data)

    def txn_update(self, transaction, collection, document_id, data):
        self.update_document(collection, document_id, data)

    def txn_delete(self, transaction, collection, document_id):
        self.delete_document(collection, document_id)

    def set_document(self, collection, document_id, data):
        self.store[(collection, document_id)] = dict(data)
        return True

    def get_document(self, collection, document_id):
        doc = self.store.get((collection, document_id))
        return dict(doc) if doc is not None else None

    def update_document(self, collection, document_id, data):
        self.store[(collection, document_id)].update(data)
        return True

    def delete_document(self, collection, document_id):
        self.store.pop((collection, document_id), None)
        return True

    def get_documents(self, collection, document_ids):
        return {
            doc_id: dict(self.store[(collection, doc_id)])
            for doc_id in document_ids
            if (collection, doc_id) in self.store
        }

    def delete_documents(self, collection, document_ids):
        for doc_id in document_ids:
            self.store.pop((collection, doc_id), None)
        return len(document_ids)

    def get_collection(self, collection):
        return [
            {"id": doc_id, **data}
            for (coll, doc_id), data in self.store.items()
            if coll == collection
        ]

    def query_collection(self, collection, field, operator, value):
        assert operator == "=="
        return [item for item in self.get_collection(collection) if item.get(field) == value]

    def create_user(self, email, password, display_name=""):
        self.created.append({"email": email, "password": password, "display_name": display_name})
        return {"user_id": "new-student-uid", "email": email}

    def delete_user(self, user_id):
        self.deleted_users.append(user_id)
        return True

    def verify_id_token(self, token, check_revoked=True):
        if token == "bad-token":
            raise ValueError("Invalid ID token")
        return dict(self.phone_token_payload)

    def get_user_by_email(self, email):
        return None


def seed_products(firebase: FakeFirebase) -> dict[str, dict[str, Any]]:
    """The four default products, keyed by name."""
    ProductService(firebase=firebase).seed_defaults()
    return {item["name"]: item for item in ProductService(firebase=firebase).list_products()}


def add_product(firebase: FakeFirebase, name: str, category: str, **extra) -> dict[str, Any]:
    return ProductService(firebase=firebase).create_product(
        ProductCreateRequest(name=name, category=category, **extra)
    )


def seed_campuses(firebase: FakeFirebase) -> None:
    """One NIAT campus with two batches, one Non NIAT college with a batch."""
    stamp = {
        "created_by": "admin-1",
        "created_at": "2026-01-01T10:00:00+05:30",
        "updated_at": "2026-01-01T10:00:00+05:30",
    }
    firebase.set_document(
        "universities",
        "uni-niat",
        {"name": "NIAT Hyderabad", "location": "Hyderabad", "college_type": "NIAT", **stamp},
    )
    firebase.set_document(
        "universities",
        "uni-other",
        {"name": "Other College", "location": "Pune", "college_type": "Non NIAT", **stamp},
    )
    for batch_id, university_id, name in (
        ("batch-1", "uni-niat", "2024"),
        ("batch-2", "uni-niat", "2025"),
        ("batch-x", "uni-other", "2024"),
    ):
        firebase.set_document(
            "batches", batch_id, {"university_id": university_id, "name": name, **stamp}
        )
