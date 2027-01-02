"""
Resources: hackathon-skill videos and each student's progress on them.
"""

import logging
from typing import Any

from app.exceptions import BadRequestError
from app.models.resource_model import ResourceCreateRequest, ResourceUpdateRequest
from app.services.firebase import FirebaseService
from app.utils.ids import new_id
from app.utils.time import now_ist_iso
from app.utils.video_link import VIDEO_LINK_ERROR, parse_video_link


logger = logging.getLogger(__name__)


def _video_fields(url: str) -> dict[str, str]:
    parsed = parse_video_link(url)
    if not parsed:
        raise BadRequestError(VIDEO_LINK_ERROR)
    provider, video_id = parsed
    return {"video_url": url.strip(), "video_provider": provider, "video_id": video_id}


def _status_of(progress: dict[str, Any] | None) -> str:
    if not progress:
        return "not_started"
    if progress.get("completed_at"):
        return "completed"
    if progress.get("opened_at"):
        return "opened"
    return "not_started"


class ResourceService:
    """Super Admin manages ``resources``; students write ``resource_progress``."""

    collection = "resources"
    progress_collection = "resource_progress"

    def __init__(self, firebase: FirebaseService | None = None):
        self.firebase = firebase or FirebaseService()

    # ---- Super Admin ----

    def list_resources(self) -> list[dict[str, Any]]:
        """Every resource, hidden ones too, in the admin's order."""
        resources = self.firebase.get_collection(self.collection)
        resources.sort(key=lambda r: (int(r.get("order") or 0), str(r.get("created_at") or "")))
        return resources

    def get_resource(self, resource_id: str) -> dict[str, Any] | None:
        document = self.firebase.get_document(self.collection, resource_id)
        if not document:
            return None
        return {"id": resource_id, **document}

    def create_resource(self, request: ResourceCreateRequest, created_by: str) -> dict[str, Any]:
        """New resources go to the end of the list."""
        video = _video_fields(request.video_url)
        existing = self.firebase.get_collection(self.collection)
        last = max((int(item.get("order") or 0) for item in existing), default=0)
        resource_id = new_id()
        now = now_ist_iso()
        document = {
            "title": request.title,
            "description": request.description,
            **video,
            "topic": request.topic,
            "is_hidden": request.is_hidden,
            "order": last + 1,
            "created_by": created_by,
            "updated_by": created_by,
            "created_at": now,
            "updated_at": now,
        }
        self.firebase.set_document(self.collection, resource_id, document)
        return {"id": resource_id, **document}

    def update_resource(
        self,
        resource_id: str,
        request: ResourceUpdateRequest,
        updated_by: str,
    ) -> dict[str, Any] | None:
        existing = self.firebase.get_document(self.collection, resource_id)
        if not existing:
            return None

        update: dict[str, Any] = {}
        if request.title is not None:
            update["title"] = request.title
        if "description" in request.model_fields_set:
            update["description"] = request.description
        if request.video_url is not None:
            update.update(_video_fields(request.video_url))
        if request.topic is not None:
            update["topic"] = request.topic
        if request.is_hidden is not None:
            update["is_hidden"] = request.is_hidden

        if update:
            update["updated_by"] = updated_by
            update["updated_at"] = now_ist_iso()
            self.firebase.update_document(self.collection, resource_id, update)
        return self.get_resource(resource_id)

    def delete_resource(self, resource_id: str) -> bool:
        if not self.firebase.get_document(self.collection, resource_id):
            return False
        self.firebase.delete_document(self.collection, resource_id)
        return True

    def reorder_resources(self, ids: list[str], updated_by: str) -> list[dict[str, Any]]:
        """``ids`` must name every resource exactly once."""
        current = {str(item.get("id")) for item in self.firebase.get_collection(self.collection)}
        if len(ids) != len(set(ids)) or set(ids) != current:
            raise BadRequestError("Send every resource id exactly once.")
        now = now_ist_iso()
        self.firebase.batch_write(
            [
                {
                    "type": "update",
                    "collection": self.collection,
                    "document_id": resource_id,
                    "data": {"order": index, "updated_by": updated_by, "updated_at": now},
                }
                for index, resource_id in enumerate(ids, start=1)
            ]
        )
        return self.list_resources()

    def progress_summary(self, university_id: str | None = None) -> list[dict[str, Any]]:
        """Opened and completed counts per resource, optionally for one university."""
        if university_id:
            rows = self.firebase.query_collection(
                self.progress_collection, "university_id", "==", university_id
            )
        else:
            rows = self.firebase.get_collection(self.progress_collection)
        opened: dict[str, int] = {}
        completed: dict[str, int] = {}
        for row in rows:
            resource_id = str(row.get("resource_id") or "")
            if row.get("opened_at") or row.get("completed_at"):
                opened[resource_id] = opened.get(resource_id, 0) + 1
            if row.get("completed_at"):
                completed[resource_id] = completed.get(resource_id, 0) + 1
        return [
            {
                "resource_id": item["id"],
                "title": item.get("title") or "",
                "topic": item.get("topic") or "",
                "is_hidden": bool(item.get("is_hidden")),
                "opened_count": opened.get(item["id"], 0),
                "completed_count": completed.get(item["id"], 0),
            }
            for item in self.list_resources()
        ]

    # ---- Students ----

    def list_for_student(self, user_id: str) -> list[dict[str, Any]]:
        """Visible resources in order, each with this student's status."""
        progress = {
            str(row.get("resource_id")): row
            for row in self.firebase.query_collection(
                self.progress_collection, "user_id", "==", user_id
            )
        }
        items = []
        for resource in self.list_resources():
            if resource.get("is_hidden"):
                continue
            row = progress.get(resource["id"])
            items.append(
                {
                    **resource,
                    "status": _status_of(row),
                    "opened_at": (row or {}).get("opened_at"),
                    "completed_at": (row or {}).get("completed_at"),
                }
            )
        return items

    def record_progress(
        self,
        resource_id: str,
        user_id: str,
        university_id: str | None,
        status: str,
    ) -> dict[str, Any] | None:
        """
        Mark a resource opened or completed. None when it is missing or hidden.

        Opening again never undoes a completed resource.
        """
        resource = self.firebase.get_document(self.collection, resource_id)
        if not resource or resource.get("is_hidden"):
            return None

        doc_id = f"{user_id}_{resource_id}"
        existing = self.firebase.get_document(self.progress_collection, doc_id) or {}
        now = now_ist_iso()
        document = {
            "user_id": user_id,
            "resource_id": resource_id,
            "university_id": university_id or existing.get("university_id"),
            "opened_at": existing.get("opened_at") or now,
            "completed_at": existing.get("completed_at"),
        }
        if status == "completed" and not document["completed_at"]:
            document["completed_at"] = now
        if any(existing.get(key) != value for key, value in document.items()):
            self.firebase.set_document(self.progress_collection, doc_id, document)
        return {
            "resource_id": resource_id,
            "status": _status_of(document),
            "opened_at": document["opened_at"],
            "completed_at": document["completed_at"],
        }
