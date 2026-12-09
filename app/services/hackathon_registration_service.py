"""
Hackathon registration: per-hackathon settings, student sign-ups, admin list.

Collection ``hackathon_registrations``: one doc per (hackathon, student), id
``{hackathon_id}_{user_id}``. Student details are copied at registration time.

Collection ``hackathon_registration_counts``: one ``{count}`` doc per hackathon,
changed only inside a transaction together with the registration doc, so
``max_registrations`` cannot be passed when many students register at once.
A hackathon with registrations but no counter yet starts from a count of them.
"""

from __future__ import annotations

import csv
import io
import re
from typing import Any

from app.exceptions import (
    ConflictError,
    ForbiddenError,
    NotEligibleError,
    NotFoundError,
    UnprocessableError,
)
from app.models.hackathon_registration_model import RegistrationSettingsUpdateRequest
from app.models.university_model import COLLEGE_TYPE_NIAT
from app.models.user_model import CurrentUser
from app.services.firebase import FirebaseService
from app.services.hackathon_service import HackathonService
from app.services.product_service import ProductService
from app.services.university_service import UniversityService
from app.services.user_service import UserService
from app.utils.hackathon_registration import (
    BATCH_NOT_ELIGIBLE,
    CAMPUS_NOT_ELIGIBLE,
    PRODUCT_NOT_ELIGIBLE,
    ineligible_reason,
    profile_ineligible_reason,
    registration_settings,
)
from app.utils.hackathon_visibility import normalize_visibility, student_can_see
from app.utils.time import now_ist, now_ist_iso

REGISTRATIONS = "hackathon_registrations"
COUNTS = "hackathon_registration_counts"
# TeamService owns these; it imports this module, so the names are repeated here.
ENROLLMENTS = "hackathon_enrollments"
SUBMISSIONS = "submissions"

EXPORT_COLUMNS = ("Name", "Email", "Product", "Campus", "Batch", "Registered At")

_REASON_MESSAGES = {
    PRODUCT_NOT_ELIGIBLE: "This hackathon is not open to your product.",
    CAMPUS_NOT_ELIGIBLE: "This hackathon is not open to your campus.",
    BATCH_NOT_ELIGIBLE: "This hackathon is not open to your batch.",
}


class HackathonRegistrationService:
    def __init__(
        self,
        firebase: FirebaseService | None = None,
        hackathon_service: HackathonService | None = None,
        user_service: UserService | None = None,
    ):
        self.firebase = firebase or FirebaseService()
        self.hackathon_service = hackathon_service or HackathonService(firebase=self.firebase)
        self.user_service = user_service or UserService(firebase=self.firebase)

    # --- settings ---

    def get_settings(self, hackathon_id: str) -> dict[str, Any]:
        hackathon = self._require_hackathon(hackathon_id)
        visibility = normalize_visibility(hackathon)
        catalogue = UniversityService(firebase=self.firebase)
        batches_by_uni: dict[str, list[dict[str, str]]] = {}
        for batch in catalogue.list_batches():
            batches_by_uni.setdefault(batch["university_id"], []).append(
                {"id": batch["id"], "name": batch["name"]}
            )
        universities = [
            {
                "id": uni["id"],
                "name": uni["name"],
                "location": uni["location"],
                "display_label": uni["display_label"],
                "batches": batches_by_uni.get(uni["id"], []),
            }
            for uni in catalogue.list_universities()
            if uni["college_type"] == COLLEGE_TYPE_NIAT
        ]
        products = [
            {
                "id": item["id"],
                "name": item["name"],
                "category": item["category"],
                "is_active": item["is_active"],
            }
            for item in ProductService(firebase=self.firebase).list_products()
        ]
        return {
            "hackathon_id": hackathon["id"],
            **registration_settings(hackathon),
            "registered_count": self.registered_count(hackathon["id"]),
            "all_products": visibility["all_products"],
            "product_ids": visibility["product_ids"],
            "products": products,
            "universities": universities,
        }

    def save_settings(
        self, hackathon_id: str, request: RegistrationSettingsUpdateRequest
    ) -> dict[str, Any]:
        hackathon = self._require_hackathon(hackathon_id)
        self.check_campuses(request.eligible_university_ids, request.eligible_batch_ids)

        # Left out keeps the saved limit; null removes it.
        limit = (
            request.max_registrations
            if "max_registrations" in request.model_fields_set
            else registration_settings(hackathon)["max_registrations"]
        )
        update: dict[str, Any] = {
            "registration_required": request.registration_required,
            "eligible_university_ids": request.eligible_university_ids,
            "eligible_batch_ids": request.eligible_batch_ids,
            "max_registrations": limit,
            "updated_at": now_ist_iso(),
        }
        if request.all_products is not None or request.product_ids is not None:
            current = normalize_visibility(hackathon)
            all_products = (
                request.all_products
                if request.all_products is not None
                else current["all_products"]
            )
            product_ids = (
                request.product_ids if request.product_ids is not None else current["product_ids"]
            )
            try:
                product_ids = self.hackathon_service.checked_product_ids(all_products, product_ids)
            except ValueError as exc:
                raise UnprocessableError(str(exc), code="INVALID_PRODUCTS") from exc
            # Keep the stored campus rule as it is; only the product part changes.
            stored = hackathon.get("visibility")
            visibility = dict(stored) if isinstance(stored, dict) else dict(current)
            visibility["all_products"] = all_products
            visibility["product_ids"] = product_ids
            update["visibility"] = visibility

        hid = hackathon["id"]
        seed = self.registered_count(hid)

        def _save(txn: Any) -> None:
            # Reading the counter here makes a register running at the same time retry.
            count = self._count_in(txn, hid, seed)
            if limit is not None and count > limit:
                raise UnprocessableError(
                    f"{count} students are already registered. Set the limit to {count} "
                    "or more, or leave it empty.",
                    code="MAX_BELOW_CURRENT",
                )
            self.firebase.txn_update(txn, self.hackathon_service.collection, hid, update)

        self.firebase.run_transaction(_save)
        return self.get_settings(hid)

    # --- count ---

    def registered_count(self, hackathon_id: str) -> int:
        counter = self.firebase.get_document(COUNTS, hackathon_id)
        if counter is not None:
            return int(counter.get("count") or 0)
        rows = self.firebase.query_collection(REGISTRATIONS, "hackathon_id", "==", hackathon_id)
        return len(rows)

    def _count_in(self, txn: Any, hackathon_id: str, seed: int) -> int:
        """The counter as read in ``txn``; ``seed`` when the counter does not exist yet."""
        counter = self.firebase.txn_get(txn, COUNTS, hackathon_id)
        return int(counter.get("count") or 0) if counter is not None else seed

    def _set_count(self, txn: Any, hackathon_id: str, count: int) -> None:
        self.firebase.txn_set(
            txn, COUNTS, hackathon_id, {"count": max(count, 0), "updated_at": now_ist_iso()}
        )

    def check_campuses(self, university_ids: list[str], batch_ids: list[str]) -> None:
        """422 unless every campus is NIAT and every batch is in the selected campuses."""
        catalogue = UniversityService(firebase=self.firebase)
        niat = {
            uni["id"]
            for uni in catalogue.list_universities()
            if uni["college_type"] == COLLEGE_TYPE_NIAT
        }
        for uni_id in university_ids:
            if uni_id not in niat:
                raise UnprocessableError("Select NIAT campuses only", code="CAMPUS_NOT_NIAT")
        if not batch_ids:
            return
        owner = {batch["id"]: batch["university_id"] for batch in catalogue.list_batches()}
        allowed = set(university_ids) if university_ids else niat
        for batch_id in batch_ids:
            if batch_id not in owner:
                raise UnprocessableError("One or more batches do not exist", code="UNKNOWN_BATCH")
            if owner[batch_id] not in allowed:
                raise UnprocessableError(
                    "Each batch must belong to a selected campus",
                    code="BATCH_NOT_IN_CAMPUSES",
                )

    # --- students ---

    def register(self, hackathon_id: str, user: CurrentUser) -> dict[str, Any]:
        """Register the student. A second call returns the same registration."""
        if user.role != "student":
            raise ForbiddenError("Only students can register", code="STUDENTS_ONLY")
        hackathon = self._require_hackathon(hackathon_id)
        doc_id = self._doc_id(hackathon["id"], user.user_id)
        existing = self.firebase.get_document(REGISTRATIONS, doc_id)
        if existing:
            return {"id": doc_id, **existing}

        profile = self.user_service.get_user(user.user_id) or {}
        reason = profile_ineligible_reason(hackathon, profile)
        if reason:
            raise NotEligibleError(_REASON_MESSAGES[reason], reason=reason)
        if not student_can_see(
            hackathon,
            profile.get("university_id"),
            profile.get("batch_id"),
            profile.get("product_id"),
            profile.get("product_category"),
        ):
            raise ForbiddenError(
                "This hackathon is not open to your product, campus, or batch.",
                code="NOT_VISIBLE",
            )

        doc = {
            "hackathon_id": hackathon["id"],
            "user_id": user.user_id,
            "name": profile.get("name") or user.name or "",
            "email": profile.get("email") or user.email,
            "product_id": profile.get("product_id"),
            "product_name": profile.get("product_name"),
            "product_category": profile.get("product_category"),
            "university_id": profile.get("university_id"),
            "university": profile.get("university"),
            "batch_id": profile.get("batch_id"),
            "batch_name": profile.get("batch_name"),
            "registered_at": now_ist_iso(),
        }
        hid = hackathon["id"]
        seed = self.registered_count(hid)

        def _write(txn: Any) -> dict[str, Any]:
            # Read the limit here too, so an admin lowering it at the same time is seen.
            current = self.firebase.txn_get(txn, self.hackathon_service.collection, hid) or {}
            found = self.firebase.txn_get(txn, REGISTRATIONS, doc_id)
            count = self._count_in(txn, hid, seed)
            if found:
                return {"id": doc_id, **found}
            limit = registration_settings(current)["max_registrations"]
            if limit is not None and count >= limit:
                raise ConflictError(
                    "Registrations for this hackathon are full.",
                    code="REGISTRATIONS_FULL",
                )
            self.firebase.txn_set(txn, REGISTRATIONS, doc_id, doc)
            self._set_count(txn, hid, count + 1)
            return {"id": doc_id, **doc}

        result: dict[str, Any] = self.firebase.run_transaction(_write)
        return result

    def cancel(self, hackathon_id: str, user: CurrentUser) -> None:
        """The student drops their own registration, while they have not taken part yet."""
        if user.role != "student":
            raise ForbiddenError("Only students can register", code="STUDENTS_ONLY")
        self.remove(
            hackathon_id,
            user.user_id,
            in_use_message="You can't cancel after joining a team or submitting.",
        )

    def remove(
        self,
        hackathon_id: str,
        user_id: str,
        *,
        in_use_message: str = (
            "This student has already joined a team, enrolled, or submitted in this hackathon."
        ),
    ) -> None:
        """Delete one registration. Refused once the student has a team, round or submission."""
        hackathon = self._require_hackathon(hackathon_id)
        doc_id = self._doc_id(hackathon["id"], user_id)
        if not self.firebase.get_document(REGISTRATIONS, doc_id):
            raise NotFoundError("Not registered for this hackathon", code="NOT_REGISTERED")
        flags = self._usage(user_id, *self._participation(hackathon["id"]))
        if not flags["can_remove"]:
            raise ConflictError(in_use_message, code="REGISTRATION_IN_USE")

        hid = hackathon["id"]
        seed = self.registered_count(hid)

        def _delete(txn: Any) -> None:
            exists = self.firebase.txn_get(txn, REGISTRATIONS, doc_id)
            count = self._count_in(txn, hid, seed)
            if not exists:
                # Removed by another request since the check above; the spot is already free.
                raise NotFoundError("Not registered for this hackathon", code="NOT_REGISTERED")
            self.firebase.txn_delete(txn, REGISTRATIONS, doc_id)
            self._set_count(txn, hid, count - 1)

        self.firebase.run_transaction(_delete)

    @staticmethod
    def _usage(
        user_id: str, enrolled: set[str], with_team: set[str], submitted: set[str]
    ) -> dict[str, bool]:
        """List flags and the remove/cancel rule, from one place so they always agree."""
        flags = {
            "has_team": user_id in with_team,
            "has_enrollment": user_id in enrolled,
            "has_submission": user_id in submitted,
        }
        return {**flags, "can_remove": not any(flags.values())}

    def _participation(self, hackathon_id: str) -> tuple[set[str], set[str], set[str]]:
        """Students with any round enrollment, with a team, and with a submission."""
        enrolled: set[str] = set()
        with_team: set[str] = set()
        team_members: dict[str, set[str]] = {}
        for row in self.firebase.query_collection(ENROLLMENTS, "hackathon_id", "==", hackathon_id):
            user_id = str(row.get("user_id") or "")
            if not user_id:
                continue
            enrolled.add(user_id)
            team_id = str(row.get("team_id") or "").strip()
            if team_id:
                with_team.add(user_id)
                team_members.setdefault(team_id, set()).add(user_id)

        submitted: set[str] = set()
        for row in self.firebase.query_collection(SUBMISSIONS, "hackathon_id", "==", hackathon_id):
            student_id = str(row.get("student_id") or "")
            if student_id:
                submitted.add(student_id)
            # A team submission counts for every member, not only the leader who sent it.
            team_id = str(row.get("hackathon_team_id") or "").strip()
            submitted |= team_members.get(team_id, set())
        return enrolled, with_team, submitted

    def require_registered(self, hackathon: dict[str, Any], user_id: str) -> None:
        """The one check for teams, enrollment and submissions."""
        if not registration_settings(hackathon)["registration_required"]:
            return
        doc_id = self._doc_id(str(hackathon.get("id") or ""), user_id)
        if self.firebase.get_document(REGISTRATIONS, doc_id):
            return
        raise ForbiddenError(
            "Register for this hackathon first.",
            code="REGISTRATION_REQUIRED",
        )

    def statuses_for_student(
        self, user: CurrentUser, hackathons: list[dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """is_registered / is_eligible / not_eligible_reason / registration_full /
        spots_left per hackathon id."""
        registered = {
            str(row.get("hackathon_id"))
            for row in self.firebase.query_collection(REGISTRATIONS, "user_id", "==", user.user_id)
        }
        limited = [
            str(hackathon.get("id") or "")
            for hackathon in hackathons
            if registration_settings(hackathon)["max_registrations"] is not None
        ]
        counters = self.firebase.get_documents(COUNTS, limited) if limited else {}
        out: dict[str, dict[str, Any]] = {}
        for hackathon in hackathons:
            hackathon_id = str(hackathon.get("id") or "")
            reason = ineligible_reason(
                hackathon,
                university_id=user.university_id,
                batch_id=user.batch_id,
                product_id=user.product_id,
                product_category=user.product_category,
            )
            limit = registration_settings(hackathon)["max_registrations"]
            spots_left = None
            if limit is not None:
                counter = counters.get(hackathon_id)
                count = (
                    int(counter.get("count") or 0)
                    if counter is not None
                    else self.registered_count(hackathon_id)
                )
                spots_left = max(limit - count, 0)
            out[hackathon_id] = {
                "is_registered": hackathon_id in registered,
                "is_eligible": reason is None,
                "not_eligible_reason": reason,
                "registration_full": spots_left == 0,
                "spots_left": spots_left,
            }
        return out

    def statuses_for_hackathon_ids(
        self, user: CurrentUser, hackathon_ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        """Same as ``statuses_for_student`` for catalog cards, which carry only the id."""
        wanted = set(hackathon_ids)
        hackathons = [
            row
            for row in self.firebase.get_collection(self.hackathon_service.collection)
            if row.get("id") in wanted
        ]
        return self.statuses_for_student(user, hackathons)

    # --- admin ---

    def list_registrations(
        self,
        hackathon_id: str,
        *,
        page: int = 1,
        page_size: int = 20,
        university_id: str | None = None,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        rows = self._filtered(hackathon_id, university_id, batch_id)
        start = (page - 1) * page_size
        end = start + page_size
        items = rows[start:end]
        if items:
            participation = self._participation(str(items[0]["hackathon_id"]))
            for row in items:
                row.update(self._usage(str(row.get("user_id") or ""), *participation))
        hackathon = self._require_hackathon(hackathon_id)
        return {
            "items": items,
            "total": len(rows),
            "page": page,
            "page_size": page_size,
            "registered_count": self.registered_count(hackathon["id"]),
            "max_registrations": registration_settings(hackathon)["max_registrations"],
        }

    def export_csv(
        self,
        hackathon_id: str,
        *,
        university_id: str | None = None,
        batch_id: str | None = None,
    ) -> tuple[bytes, str]:
        hackathon = self._require_hackathon(hackathon_id)
        rows = self._filtered(hackathon_id, university_id, batch_id)
        buffer = io.StringIO()
        buffer.write("﻿")
        writer = csv.writer(buffer)
        writer.writerow(EXPORT_COLUMNS)
        for row in rows:
            writer.writerow(
                [
                    _cell(row.get("name")),
                    _cell(row.get("email")),
                    _cell(row.get("product_name")),
                    _cell(row.get("university")),
                    _cell(row.get("batch_name")),
                    _cell(row.get("registered_at")),
                ]
            )
        slug = re.sub(r"[^a-z0-9]+", "-", str(hackathon.get("name") or "").casefold()).strip("-")
        filename = f"registrations-{slug or 'hackathon'}-{now_ist():%Y%m%d-%H%M}.csv"
        return buffer.getvalue().encode("utf-8"), filename

    def _filtered(
        self, hackathon_id: str, university_id: str | None, batch_id: str | None
    ) -> list[dict[str, Any]]:
        hackathon = self._require_hackathon(hackathon_id)
        rows = self.firebase.query_collection(REGISTRATIONS, "hackathon_id", "==", hackathon["id"])
        uni = (university_id or "").strip()
        batch = (batch_id or "").strip()
        if uni:
            rows = [row for row in rows if row.get("university_id") == uni]
        if batch:
            rows = [row for row in rows if row.get("batch_id") == batch]
        rows.sort(key=lambda row: str(row.get("registered_at") or ""), reverse=True)
        return rows

    def _require_hackathon(self, hackathon_id: str) -> dict[str, Any]:
        hackathon = self.hackathon_service.get_hackathon(hackathon_id.strip())
        if not hackathon:
            raise NotFoundError("Hackathon not found", code="HACKATHON_NOT_FOUND")
        return hackathon

    @staticmethod
    def _doc_id(hackathon_id: str, user_id: str) -> str:
        return f"{hackathon_id.strip()}_{user_id}"


def _cell(value: Any) -> str:
    """Blank for missing values; a leading formula character is quoted for Excel."""
    if value is None:
        return ""
    text = str(value)
    return "'" + text if text.startswith(("=", "+", "-", "@")) else text
