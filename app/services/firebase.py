"""
Firebase service for the Firestore database (logins are on challazo-auth-service)
"""

import logging
import os
from typing import Any, Optional

import firebase_admin
from firebase_admin import credentials, firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from app.exceptions import InfrastructureError


logger = logging.getLogger(__name__)


class FirebaseService:
    """
    Service for Firestore operations
    """

    _instance = None
    _db = None

    def __new__(cls):
        """Singleton pattern for Firebase service"""
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        """Initialize Firebase app"""
        if not self._initialized:
            try:
                # Check if Firebase app is already initialized
                firebase_admin.get_app()
            except ValueError:
                # Firebase app not initialized, initialize it
                # Note: In production, use environment variables for sensitive data
                from dotenv import load_dotenv

                load_dotenv()

                # Get Firebase credentials from environment
                firebase_project_id = os.getenv("FIREBASE_PROJECT_ID")
                firebase_private_key = os.getenv("FIREBASE_PRIVATE_KEY")
                firebase_client_email = os.getenv("FIREBASE_CLIENT_EMAIL")

                missing = [
                    key
                    for key, value in {
                        "FIREBASE_PROJECT_ID": firebase_project_id,
                        "FIREBASE_PRIVATE_KEY": firebase_private_key,
                        "FIREBASE_CLIENT_EMAIL": firebase_client_email,
                    }.items()
                    if not value
                ]
                if missing:
                    raise ValueError("Missing Firebase configuration: " + ", ".join(missing))

                # Parse and use credentials
                cred_dict = {
                    "type": "service_account",
                    "project_id": firebase_project_id,
                    "private_key_id": os.getenv("FIREBASE_PRIVATE_KEY_ID", ""),
                    "private_key": firebase_private_key.replace("\\n", "\n"),
                    "client_email": firebase_client_email,
                    "client_id": os.getenv("FIREBASE_CLIENT_ID", ""),
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                }

                cred = credentials.Certificate(cred_dict)
                firebase_admin.initialize_app(
                    cred,
                    {"projectId": firebase_project_id},
                )

            self._db = firestore.client()
            self._initialized = True

    # ==================== Firestore Methods ====================

    def set_document(self, collection: str, document_id: str, data: dict[str, Any]) -> bool:
        """
        Set a document in Firestore

        Args:
            collection: Collection name
            document_id: Document ID
            data: Document data

        Returns:
            True if successful
        """
        try:
            self._db.collection(collection).document(document_id).set(data)
            logger.info(f"Document set: {collection}/{document_id}")
            return True
        except Exception as e:
            logger.exception("Error setting document %s/%s", collection, document_id)
            raise InfrastructureError(f"Failed to write document {collection}/{document_id}") from e

    def get_document(self, collection: str, document_id: str) -> Optional[dict[str, Any]]:
        """
        Get a document from Firestore.

        Returns ``None`` only if the document is missing. Outages raise
        ``InfrastructureError`` instead of pretending the doc was not found.
        """
        try:
            doc = self._db.collection(collection).document(document_id).get()
            return doc.to_dict() if doc.exists else None
        except Exception as e:
            logger.exception("Error getting document %s/%s", collection, document_id)
            raise InfrastructureError(f"Failed to read document {collection}/{document_id}") from e

    def update_document(self, collection: str, document_id: str, data: dict[str, Any]) -> bool:
        """
        Update a document in Firestore

        Args:
            collection: Collection name
            document_id: Document ID
            data: Data to update

        Returns:
            True if successful
        """
        try:
            self._db.collection(collection).document(document_id).update(data)
            logger.info(f"Document updated: {collection}/{document_id}")
            return True
        except Exception as e:
            logger.exception("Error updating document %s/%s", collection, document_id)
            raise InfrastructureError(
                f"Failed to update document {collection}/{document_id}"
            ) from e

    def delete_document(self, collection: str, document_id: str) -> bool:
        """
        Delete a document from Firestore

        Args:
            collection: Collection name
            document_id: Document ID

        Returns:
            True if successful
        """
        try:
            self._db.collection(collection).document(document_id).delete()
            logger.info(f"Document deleted: {collection}/{document_id}")
            return True
        except Exception as e:
            logger.exception("Error deleting document %s/%s", collection, document_id)
            raise InfrastructureError(
                f"Failed to delete document {collection}/{document_id}"
            ) from e

    def delete_documents(
        self,
        collection: str,
        document_ids: list[str],
        *,
        batch_size: int = 400,
    ) -> int:
        """
        Delete many documents from a collection (chunked batch writes).

        Returns the number of delete operations issued.
        """
        unique_ids = list(dict.fromkeys(doc_id for doc_id in document_ids if doc_id))
        if not unique_ids:
            return 0
        deleted = 0
        try:
            for offset in range(0, len(unique_ids), batch_size):
                chunk = unique_ids[offset : offset + batch_size]
                operations = [
                    {
                        "type": "delete",
                        "collection": collection,
                        "document_id": doc_id,
                    }
                    for doc_id in chunk
                ]
                self.batch_write(operations)
                deleted += len(chunk)
            logger.info("Deleted %s documents from %s", deleted, collection)
            return deleted
        except InfrastructureError:
            raise
        except Exception as e:
            logger.exception("Error bulk-deleting from %s", collection)
            raise InfrastructureError(f"Failed to bulk-delete collection {collection}") from e

    def get_documents(self, collection: str, document_ids: list[str]) -> dict[str, dict[str, Any]]:
        """
        Batch-get documents by id (Phase 7).

        Returns ``{document_id: data}`` for documents that exist. Missing ids are
        omitted. Empty input → empty dict (no RPC).
        """
        unique_ids = list(dict.fromkeys(doc_id for doc_id in document_ids if doc_id))
        if not unique_ids:
            return {}

        try:
            refs = [self._db.collection(collection).document(doc_id) for doc_id in unique_ids]
            results: dict[str, dict[str, Any]] = {}
            for snapshot in self._db.get_all(refs):
                if snapshot.exists:
                    results[snapshot.id] = snapshot.to_dict() or {}
            return results
        except Exception as e:
            logger.exception("Error batch-getting documents from %s", collection)
            raise InfrastructureError(f"Failed to batch-read collection {collection}") from e

    def get_collection(self, collection: str) -> list[dict[str, Any]]:
        """
        Get all documents from a collection.

        Returns an empty list only when the collection has no documents.
        Outages raise ``InfrastructureError``.
        """
        try:
            docs = self._db.collection(collection).stream()
            return [{"id": doc.id, **doc.to_dict()} for doc in docs]
        except Exception as e:
            logger.exception("Error getting collection %s", collection)
            raise InfrastructureError(f"Failed to list collection {collection}") from e

    def query_collection(
        self, collection: str, field: str, operator: str, value: Any
    ) -> list[dict[str, Any]]:
        """
        Query a collection.

        Returns an empty list only when there are no matches. Outages raise
        ``InfrastructureError``.
        """
        try:
            if operator not in {"==", "<", ">", "<=", ">="}:
                raise ValueError(f"Unsupported Firestore operator: {operator}")

            query = self._db.collection(collection).where(
                filter=FieldFilter(field, operator, value)
            )

            docs = query.stream()
            return [{"id": doc.id, **doc.to_dict()} for doc in docs]
        except Exception as e:
            logger.exception(
                "Error querying collection %s (%s %s ...)", collection, field, operator
            )
            raise InfrastructureError(f"Failed to query collection {collection}") from e

    def batch_write(self, operations: list[dict[str, Any]]) -> bool:
        """
        Perform batch write operations

        Args:
            operations: List of operations
                       (set, update, delete)

        Returns:
            True if successful
        """
        try:
            batch = self._db.batch()

            for operation in operations:
                op_type = operation.get("type")
                collection = operation.get("collection")
                document_id = operation.get("document_id")
                data = operation.get("data", {})

                ref = self._db.collection(collection).document(document_id)

                if op_type == "set":
                    batch.set(ref, data)
                elif op_type == "update":
                    batch.update(ref, data)
                elif op_type == "delete":
                    batch.delete(ref)

            batch.commit()
            logger.info("Batch write completed")
            return True
        except Exception as e:
            logger.exception("Error during batch write")
            raise InfrastructureError("Failed to commit Firestore batch write") from e

    # ==================== Transactions (Phase 3) ====================

    def run_transaction(self, callback):
        """
        Run ``callback(transaction)`` inside a Firestore transaction.

        The callback must use ``txn_get`` / ``txn_set`` / ``txn_update`` for
        reads and writes so concurrent updates cannot clobber each other.
        """
        from google.cloud.firestore_v1 import transactional

        from app.exceptions import AppError

        transaction = self._db.transaction()

        @transactional
        def _run(txn):
            return callback(txn)

        try:
            return _run(transaction)
        except (ValueError, AppError):
            raise
        except Exception as e:
            logger.exception("Firestore transaction failed")
            raise InfrastructureError("Firestore transaction failed") from e

    def txn_get(self, transaction, collection: str, document_id: str) -> Optional[dict[str, Any]]:
        """Read a document inside an open transaction."""
        ref = self._db.collection(collection).document(document_id)
        snapshot = ref.get(transaction=transaction)
        return snapshot.to_dict() if snapshot.exists else None

    def txn_set(
        self,
        transaction,
        collection: str,
        document_id: str,
        data: dict[str, Any],
    ) -> None:
        """Create/overwrite a document inside an open transaction."""
        ref = self._db.collection(collection).document(document_id)
        transaction.set(ref, data)

    def txn_update(
        self,
        transaction,
        collection: str,
        document_id: str,
        data: dict[str, Any],
    ) -> None:
        """Update fields on a document inside an open transaction."""
        ref = self._db.collection(collection).document(document_id)
        transaction.update(ref, data)

    def txn_delete(self, transaction, collection: str, document_id: str) -> None:
        """Delete a document inside an open transaction."""
        ref = self._db.collection(collection).document(document_id)
        transaction.delete(ref)
