"""
Application settings — admin Profile Password and Firestore DB reset.
"""

from __future__ import annotations
from app.utils.time import now_ist_iso

import hashlib
import hmac
import logging
import os
import secrets
from typing import Any

from google.cloud import storage

from app.models.settings_model import RESET_CONFIRM_PHRASE
from app.services.auth_service_client import AuthServiceCallError, AuthServiceClient
from app.services.email_service import MAIL_COLLECTION
from app.services.evaluation_routing import (
    COMPANY_KEY,
    EVALUATION_ROUTING_DOC_ID,
    PERSONAL_KEY,
    WORKER_CATALOG,
    active_sequence,
    infer_mode,
    resolve_mode,
    routing_summary,
    shares_from_document,
    validate_routing_choice,
    worker_urls,
)
from app.services.firebase import FirebaseService
from app.services.hackathon_registration_service import COUNTS, REGISTRATIONS
from app.services.team_service import TEAMS, ENROLLMENTS, JOIN_CODES
from app.utils.gcs_video import (
    build_storage_client,
    resolve_evaluation_bucket_name,
    wipe_bucket_objects,
)


logger = logging.getLogger(__name__)

DEFAULT_PROFILE_PASSWORD = "12345678"

# Everything except the Super Admin login and the Profile Password doc.
# Built-in Admin and Student roles are written back after the wipe, as on a
# fresh startup. Admin user accounts are not kept.
WIPEABLE_COLLECTIONS: tuple[str, ...] = (
    "hackathons",
    "hackathon_drafts",
    "themes",
    "universities",
    "batches",
    "evaluation_requirements",
    "ai_evaluation_metric_scoring",
    "ai_evaluation_prompts",
    # Legacy singular name (if an older deploy ever wrote here).
    "ai_evaluation_prompt",
    "submissions",
    "analysis",
    TEAMS,
    ENROLLMENTS,
    JOIN_CODES,
    REGISTRATIONS,
    COUNTS,
    "application_logs",
    "roles",
    # Job rows left by an older worker. Not written by this service.
    "github_analysis_jobs",
    # Old email code sessions and rate limits. Not written any more.
    "verification_sessions",
    "otp_rate_limits",
    MAIL_COLLECTION,
)

# Known AI prompt document ids — deleted explicitly so a listing miss cannot
# leave custom prompts behind after reset.
AI_PROMPT_DOCUMENT_IDS: tuple[str, ...] = ("checklist", "analyze_video")

SETTINGS_COLLECTION = "app_settings"
SETTINGS_DOC_ID = "security"


class AppSettingsService:
    """Manages the Profile Password and destructive admin settings actions."""

    def __init__(
        self,
        firebase: FirebaseService | None = None,
        storage_client: storage.Client | None = None,
        auth_service: AuthServiceClient | None = None,
    ):
        self.firebase = firebase or FirebaseService()
        self.storage_client = storage_client
        self.auth_service = auth_service or AuthServiceClient()

    def get_settings_public(self) -> dict[str, Any]:
        """Flags for the Application Settings UI (never returns the password)."""
        doc = self._get_security_doc()
        is_default = bool(doc.get("is_default_profile_password"))
        bucket = resolve_evaluation_bucket_name()
        wipeable = list(WIPEABLE_COLLECTIONS) + [
            "users (except super admin)",
            "auth service logins (except super admin)",
        ]
        if bucket:
            wipeable.append(f"gcs objects in gs://{bucket}")
        return {
            "profile_password_configured": bool(doc.get("profile_password_hash")),
            "default_profile_password_hint": (DEFAULT_PROFILE_PASSWORD if is_default else None),
            "wipeable_collections": wipeable,
            "evaluation_bucket_name": bucket,
            "reset_confirm_phrase": RESET_CONFIRM_PHRASE,
        }

    def get_evaluation_routing(self) -> dict[str, Any]:
        """Shares for the Application Settings video-worker section."""
        doc = self.firebase.get_document(SETTINGS_COLLECTION, EVALUATION_ROUTING_DOC_ID) or {}
        return self._routing_payload(doc)

    def set_evaluation_routing(
        self,
        *,
        personal_share: int,
        company_share: int,
        updated_by: str,
        mode: str | None = None,
    ) -> dict[str, Any]:
        """
        Save which project runs video AI analysis.

        ``personal`` or ``company`` sends every video there. ``both`` uses the
        shares. Omitting ``mode`` keeps the previous meaning of the two shares.
        The next video starts at the beginning of the saved pattern.
        """
        urls = worker_urls()
        chosen = mode or infer_mode(personal_share, company_share)
        if not chosen:
            raise ValueError("Choose the personal project, the company project, or both.")
        validate_routing_choice(
            chosen,
            personal_share,
            company_share,
            personal_configured=PERSONAL_KEY in urls,
            company_configured=COMPANY_KEY in urls,
        )

        now = now_ist_iso()
        existing = self.firebase.get_document(SETTINGS_COLLECTION, EVALUATION_ROUTING_DOC_ID) or {}
        self.firebase.set_document(
            SETTINGS_COLLECTION,
            EVALUATION_ROUTING_DOC_ID,
            {
                "mode": chosen,
                "personal_share": personal_share,
                "company_share": company_share,
                "next_index": 0,
                "created_at": existing.get("created_at") or now,
                "updated_at": now,
                "updated_by": updated_by,
            },
        )
        return self.get_evaluation_routing()

    def reserve_evaluation_worker(self) -> str:
        """
        Take the next slot in the saved pattern.

        The chosen worker is stored on the Cloud Task, so a retry stays there.
        """
        urls = worker_urls()

        def _txn(transaction):
            doc = (
                self.firebase.txn_get(transaction, SETTINGS_COLLECTION, EVALUATION_ROUTING_DOC_ID)
                or {}
            )
            personal_share, company_share = shares_from_document(
                doc,
                company_configured=COMPANY_KEY in urls,
            )
            mode = resolve_mode(doc, personal_share, company_share)
            sequence = active_sequence(
                mode,
                personal_share,
                company_share,
                personal_configured=PERSONAL_KEY in urls,
                company_configured=COMPANY_KEY in urls,
            )
            if not sequence:
                raise ValueError("No evaluation service is configured")
            next_index = doc.get("next_index") or 0
            try:
                next_index = int(next_index)
            except (TypeError, ValueError):
                next_index = 0
            if next_index < 0:
                next_index = 0
            choice = sequence[next_index % len(sequence)]
            now = now_ist_iso()
            self.firebase.txn_set(
                transaction,
                SETTINGS_COLLECTION,
                EVALUATION_ROUTING_DOC_ID,
                {
                    "mode": mode,
                    "personal_share": personal_share,
                    "company_share": company_share,
                    "next_index": next_index + 1,
                    "created_at": doc.get("created_at") or now,
                    "updated_at": doc.get("updated_at") or now,
                    "updated_by": doc.get("updated_by") or "",
                },
            )
            return choice

        return self.firebase.run_transaction(_txn)

    def _routing_payload(self, doc: dict[str, Any]) -> dict[str, Any]:
        urls = worker_urls()
        personal_share, company_share = shares_from_document(
            doc,
            company_configured=COMPANY_KEY in urls,
        )
        mode = resolve_mode(doc, personal_share, company_share)
        sequence = active_sequence(
            mode,
            personal_share,
            company_share,
            personal_configured=PERSONAL_KEY in urls,
            company_configured=COMPANY_KEY in urls,
        )
        workers = []
        for item in WORKER_CATALOG:
            key = item["key"]
            workers.append(
                {
                    "key": key,
                    "name": item["name"],
                    "project_id": item["project_id"],
                    "configured": key in urls,
                    "share": personal_share if key == PERSONAL_KEY else company_share,
                    "url": urls.get(key),
                }
            )
        try:
            next_index = int(doc.get("next_index") or 0)
        except (TypeError, ValueError):
            next_index = 0
        if next_index < 0:
            next_index = 0
        return {
            "mode": mode,
            "personal_share": personal_share,
            "company_share": company_share,
            "next_index": next_index,
            "sequence": sequence,
            "summary": routing_summary(sequence),
            "scope": "Video AI analysis. GitHub AI evaluation stays on this API.",
            "workers": workers,
        }

    def ensure_default_profile_password(self) -> None:
        """Idempotently seed Profile Password to ``12345678`` when missing."""
        existing = self.firebase.get_document(SETTINGS_COLLECTION, SETTINGS_DOC_ID)
        if existing and existing.get("profile_password_hash"):
            return
        now = now_ist_iso()
        salt, password_hash = self._hash_password(DEFAULT_PROFILE_PASSWORD)
        self.firebase.set_document(
            SETTINGS_COLLECTION,
            SETTINGS_DOC_ID,
            {
                "profile_password_salt": salt,
                "profile_password_hash": password_hash,
                "is_default_profile_password": True,
                "created_at": (existing or {}).get("created_at") or now,
                "updated_at": now,
            },
        )
        logger.info("Seeded default admin Profile Password")

    def change_profile_password(
        self,
        current_password: str,
        new_password: str,
        changed_by: str,
    ) -> None:
        """Verify current Profile Password, then store a new hash."""
        if not self.verify_profile_password(current_password):
            raise ValueError("Current profile password is incorrect")
        now = now_ist_iso()
        salt, password_hash = self._hash_password(new_password)
        existing = self._get_security_doc()
        self.firebase.set_document(
            SETTINGS_COLLECTION,
            SETTINGS_DOC_ID,
            {
                "profile_password_salt": salt,
                "profile_password_hash": password_hash,
                "is_default_profile_password": False,
                "created_at": existing.get("created_at") or now,
                "updated_at": now,
                "updated_by": changed_by,
            },
        )

    def verify_profile_password(self, password: str) -> bool:
        doc = self._get_security_doc()
        salt = doc.get("profile_password_salt")
        expected = doc.get("profile_password_hash")
        if not salt or not expected:
            # Auto-heal if seeder never ran.
            self.ensure_default_profile_password()
            doc = self._get_security_doc()
            salt = doc.get("profile_password_salt")
            expected = doc.get("profile_password_hash")
        if not salt or not expected:
            return False
        candidate = self._hash_with_salt(password, salt)
        return hmac.compare_digest(candidate, expected)

    def reset_database(
        self,
        profile_password: str,
        *,
        preserve_user_id: str,
        confirm_phrase: str,
    ) -> dict[str, Any]:
        """
        Wipe application Firestore collections, every login except Super
        Admin, and all objects in the evaluation GCS bucket.

        Preserves:
        - ``app_settings/security`` (Profile Password)
        - Firestore ``users`` with ``role == super_admin``, and their auth
          service logins
        - Built-in Admin and Student role documents (rewritten after the wipe)
        - The GCS bucket itself (only objects are deleted)
        """
        if confirm_phrase != RESET_CONFIRM_PHRASE:
            raise ValueError(f'confirm_phrase must be exactly "{RESET_CONFIRM_PHRASE}"')
        if not self.verify_profile_password(profile_password):
            raise ValueError("Profile password is incorrect")

        deleted_counts: dict[str, int] = {}

        for collection in WIPEABLE_COLLECTIONS:
            docs = self.firebase.get_collection(collection)
            ids = [d["id"] for d in docs if d.get("id")]
            # Always target known AI prompt docs even if listing was incomplete.
            if collection in ("ai_evaluation_prompts", "ai_evaluation_prompt"):
                ids = list(dict.fromkeys([*ids, *AI_PROMPT_DOCUMENT_IDS]))
            deleted_counts[collection] = self.firebase.delete_documents(collection, ids)

        # Keep only Super Admin. Admin, custom, evaluator, and student accounts go.
        users = self.firebase.get_collection("users")
        preserved_ids = {
            u["id"] for u in users if u.get("id") and u.get("role") == "super_admin"
        }
        if preserve_user_id:
            caller = next((u for u in users if u.get("id") == preserve_user_id), None)
            if caller and caller.get("role") == "super_admin":
                preserved_ids.add(preserve_user_id)

        non_admin_ids = [
            u["id"] for u in users if u.get("id") and u["id"] not in preserved_ids
        ]
        deleted_counts["users_non_admin"] = self.firebase.delete_documents("users", non_admin_ids)

        # Their logins go from the auth service too (by the Firestore id; the
        # auth service also finds a migrated user by legacy_uid). A failure is
        # logged and the reset goes on.
        auth_deleted = 0
        for uid in non_admin_ids:
            try:
                self.auth_service.delete_user(uid)
                auth_deleted += 1
            except AuthServiceCallError as exc:
                logger.warning("Failed to delete auth service user %s during reset: %s", uid, exc)
        deleted_counts["auth_service_non_admin"] = auth_deleted

        # Wipe submission videos + hackathon banners from the evaluation bucket.
        bucket_name = resolve_evaluation_bucket_name()
        deleted_counts["gcs_evaluation_bucket"] = self._wipe_evaluation_bucket(bucket_name)

        # Do not re-seed AI prompts here — reset should leave
        # ``ai_evaluation_prompts`` empty. Evaluation falls back to in-code
        # defaults until an admin saves prompts in the AI prompts UI.

        # Fresh startup writes the built-in Admin and Student roles, and the
        # Profile Password when it is missing.
        from app.services.access_service import AccessService

        AccessService(firebase=self.firebase).seed_builtin_admin_role()
        self.ensure_default_profile_password()

        logger.warning(
            "Admin %s reset Firestore application data. Counts=%s",
            preserve_user_id,
            deleted_counts,
        )
        preserved = [
            "app_settings/security",
            "users (role=super_admin)",
            "auth service logins (super_admin)",
            "roles (built-in Admin and Student)",
        ]
        if bucket_name:
            preserved.append(f"gcs bucket gs://{bucket_name} (emptied, not deleted)")
        return {
            "message": (
                "Database reset completed. Application collections and every "
                "login except Super Admin were cleared, including evaluation-"
                "bucket objects. The Super Admin account, the Profile "
                "Password, the built-in roles, and the GCS bucket itself "
                "were preserved."
            ),
            "deleted_counts": deleted_counts,
            "preserved": preserved,
        }

    def _wipe_evaluation_bucket(self, bucket_name: str | None) -> int:
        """Delete all objects in the evaluation bucket; never delete the bucket."""
        if not bucket_name:
            logger.warning(
                "EVALUATION_BUCKET_NAME / VIDEO_BUCKET_NAME not set; "
                "skipping GCS wipe during database reset"
            )
            return 0
        try:
            client = self.storage_client or build_storage_client(
                os.getenv("GOOGLE_CLOUD_PROJECT") or os.getenv("FIREBASE_PROJECT_ID") or None
            )
            return wipe_bucket_objects(client, bucket_name)
        except Exception as exc:
            logger.exception(
                "Failed to wipe evaluation bucket gs://%s during reset: %s",
                bucket_name,
                exc,
            )
            # Do not fail the whole reset if GCS wipe fails — Firestore/Auth
            # cleanup already ran. Surface zero so admins can retry / manual wipe.
            return 0

    def _get_security_doc(self) -> dict[str, Any]:
        return self.firebase.get_document(SETTINGS_COLLECTION, SETTINGS_DOC_ID) or {}

    @staticmethod
    def _hash_password(password: str) -> tuple[str, str]:
        salt = secrets.token_hex(16)
        return salt, AppSettingsService._hash_with_salt(password, salt)

    @staticmethod
    def _hash_with_salt(password: str, salt: str) -> str:
        iterations = int(os.getenv("PROFILE_PASSWORD_PBKDF2_ITERATIONS", "120000"))
        digest = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt.encode("utf-8"),
            iterations,
        )
        return digest.hex()
