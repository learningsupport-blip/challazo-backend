"""
Resources: uploaded hackathon-skill videos and each student's progress on them.

Videos use the same upload rules as student demo videos: the browser PUTs the
file to a signed URL in the evaluation bucket, then the resource is saved with
that object's ``gs://`` path. Playback is a short-lived signed URL.
"""

import logging
import os
import re
from typing import Any

from google.cloud import storage
from pydantic import ValidationError

from app.exceptions import BadRequestError, ConflictError
from app.models.resource_model import (
    OTHER_TOPIC,
    ResourceCreateRequest,
    ResourceResponse,
    ResourceUpdateRequest,
)
from app.services.firebase import FirebaseService
from app.utils.gcs_video import (
    build_storage_client,
    generate_signed_upload_url,
    generate_signed_video_url,
    parse_gs_uri,
    resolve_evaluation_bucket_name,
)
from app.utils.ids import new_id
from app.utils.time import now_ist_iso
from app.utils.video_upload import (
    ALLOWED_VIDEO_TYPES,
    MAX_VIDEO_UPLOAD_BYTES,
    assert_video_size,
    resolve_video_content_type_from_metadata,
)


logger = logging.getLogger(__name__)

OBJECT_PREFIX = "resources/"
_EXTENSIONS = "|".join(re.escape(ext.lstrip(".")) for ext in ALLOWED_VIDEO_TYPES.values())
# resources/<id>/video.<ext>, the only name upload-url hands out.
_OBJECT_NAME = re.compile(rf"^resources/[A-Za-z0-9_-]+/video\.(?:{_EXTENSIONS})$")


def _status_of(progress: dict[str, Any] | None) -> str:
    if not progress:
        return "not_started"
    if progress.get("completed_at"):
        return "completed"
    if progress.get("opened_at"):
        return "opened"
    return "not_started"


def _check_custom_topic(topic: str, custom_topic: str | None) -> None:
    if topic == OTHER_TOPIC and not custom_topic:
        raise BadRequestError("Enter a custom topic when the topic is Other.")
    if topic != OTHER_TOPIC and custom_topic:
        raise BadRequestError("Custom topic is only for the Other topic.")


class ResourceService:
    """Super Admin manages ``resources``; students write ``resource_progress``."""

    collection = "resources"
    progress_collection = "resource_progress"

    def __init__(
        self,
        firebase: FirebaseService | None = None,
        storage_client: storage.Client | None = None,
        bucket_name: str | None = None,
    ):
        self.firebase = firebase or FirebaseService()
        self.storage_client = storage_client
        self.bucket_name = bucket_name or resolve_evaluation_bucket_name()

    # ---- Videos ----

    def _storage(self) -> storage.Client:
        if self.storage_client is None:
            project = os.getenv("GOOGLE_CLOUD_PROJECT") or os.getenv("FIREBASE_PROJECT_ID")
            self.storage_client = build_storage_client(project or None)
        return self.storage_client

    def _require_bucket(self) -> str:
        if not self.bucket_name:
            raise ValueError(
                "Video storage is not configured (EVALUATION_BUCKET_NAME or VIDEO_BUCKET_NAME)"
            )
        return self.bucket_name

    def prepare_upload(self, filename: str, content_type: str | None, size: int) -> dict[str, Any]:
        """Signed PUT URL for a new resource video, checked like a demo video."""
        bucket_name = self._require_bucket()
        resolved_type, extension = resolve_video_content_type_from_metadata(content_type, filename)
        assert_video_size(size, max_bytes=MAX_VIDEO_UPLOAD_BYTES, via="signed")
        object_name = f"{OBJECT_PREFIX}{new_id()}/video{extension}"
        expires_in = int(os.getenv("VIDEO_UPLOAD_URL_EXPIRY_SECONDS", "3600"))
        upload_url = generate_signed_upload_url(
            self._storage(),
            bucket_name,
            object_name,
            resolved_type,
            expiry_seconds=expires_in,
        )
        return {
            "upload_url": upload_url,
            "video_path": f"gs://{bucket_name}/{object_name}",
            "object_name": object_name,
            "content_type": resolved_type,
            "required_headers": {"Content-Type": resolved_type},
            "expires_in_seconds": expires_in,
            "max_upload_bytes": MAX_VIDEO_UPLOAD_BYTES,
        }

    def _checked_video_path(self, value: str, resource_id: str | None = None) -> str:
        """``gs://`` path of an uploaded resource video. Takes the object name too."""
        bucket_name = self._require_bucket()
        text = value.strip()
        if text.startswith("gs://"):
            try:
                bucket, object_name = parse_gs_uri(text)
            except ValueError:
                raise BadRequestError("Invalid video_path.") from None
            if bucket != bucket_name:
                raise BadRequestError("Invalid video_path.")
        else:
            object_name = text
        if not _OBJECT_NAME.match(object_name):
            raise BadRequestError("Invalid video_path.")

        video_path = f"gs://{bucket_name}/{object_name}"
        for item in self.firebase.query_collection(self.collection, "video_path", "==", video_path):
            if item.get("id") != resource_id:
                raise ConflictError("This video is already used by another resource.")

        blob = self._storage().bucket(bucket_name).blob(object_name)
        if not blob.exists():
            raise BadRequestError("Video has not been uploaded yet. Finish the upload, then save.")
        blob.reload()
        assert_video_size(int(blob.size or 0), max_bytes=MAX_VIDEO_UPLOAD_BYTES, via="signed")
        return video_path

    def _delete_video(self, video_path: str | None) -> None:
        """Best effort: a leftover object is not worth failing the request."""
        if not video_path:
            return
        try:
            bucket_name, object_name = parse_gs_uri(video_path)
            self._storage().bucket(bucket_name).blob(object_name).delete()
        except Exception as exc:
            logger.warning("Could not delete resource video %s: %s", video_path, exc)

    def _play_url(self, video_path: str | None) -> str | None:
        if not video_path:
            return None
        return generate_signed_video_url(self._storage(), video_path)

    # ---- Super Admin ----

    def _ordered(self) -> list[dict[str, Any]]:
        """Readable resources in order. A broken doc is skipped, not a failed page."""
        resources = []
        for item in self.firebase.get_collection(self.collection):
            try:
                ResourceResponse(**item)
            except ValidationError as exc:
                logger.warning("Skipping unreadable resource %s: %s", item.get("id"), exc)
                continue
            resources.append(item)
        resources.sort(key=lambda r: (int(r.get("order") or 0), str(r.get("created_at") or "")))
        return resources

    def list_resources(self) -> list[dict[str, Any]]:
        """Every resource, hidden ones too, in the admin's order."""
        return [
            {**item, "video_play_url": self._play_url(item.get("video_path"))}
            for item in self._ordered()
        ]

    def get_resource(self, resource_id: str) -> dict[str, Any] | None:
        document = self.firebase.get_document(self.collection, resource_id)
        if not document:
            return None
        return {
            "id": resource_id,
            **document,
            "video_play_url": self._play_url(document.get("video_path")),
        }

    def create_resource(self, request: ResourceCreateRequest, created_by: str) -> dict[str, Any]:
        """New resources go to the end of the list."""
        _check_custom_topic(request.topic, request.custom_topic)
        video_path = self._checked_video_path(request.video_path)
        last = max((int(item.get("order") or 0) for item in self._ordered()), default=0)
        resource_id = new_id()
        now = now_ist_iso()
        document = {
            "title": request.title,
            "description": request.description,
            "video_path": video_path,
            "topic": request.topic,
            "custom_topic": request.custom_topic,
            "is_hidden": request.is_hidden,
            "order": last + 1,
            "created_by": created_by,
            "updated_by": created_by,
            "created_at": now,
            "updated_at": now,
        }
        self.firebase.set_document(self.collection, resource_id, document)
        return {"id": resource_id, **document, "video_play_url": self._play_url(video_path)}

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

        topic = request.topic or str(existing.get("topic") or "")
        if "custom_topic" in request.model_fields_set:
            custom_topic = request.custom_topic
        elif topic != OTHER_TOPIC:
            # Moving to a fixed topic drops the old custom text.
            custom_topic = None
        else:
            custom_topic = existing.get("custom_topic")
        if request.topic is not None or "custom_topic" in request.model_fields_set:
            _check_custom_topic(topic, custom_topic)
            update["topic"] = topic
            update["custom_topic"] = custom_topic

        old_video = existing.get("video_path")
        if request.video_path is not None:
            new_video = self._checked_video_path(request.video_path, resource_id)
            if new_video != old_video:
                update["video_path"] = new_video
        if request.is_hidden is not None:
            update["is_hidden"] = request.is_hidden

        if update:
            update["updated_by"] = updated_by
            update["updated_at"] = now_ist_iso()
            self.firebase.update_document(self.collection, resource_id, update)
        if "video_path" in update:
            self._delete_video(old_video)
        return self.get_resource(resource_id)

    def delete_resource(self, resource_id: str) -> bool:
        existing = self.firebase.get_document(self.collection, resource_id)
        if not existing:
            return False
        self.firebase.delete_document(self.collection, resource_id)
        self._delete_video(existing.get("video_path"))
        return True

    def reorder_resources(self, ids: list[str], updated_by: str) -> list[dict[str, Any]]:
        """``ids`` must name every readable resource exactly once."""
        current = {str(item.get("id")) for item in self._ordered()}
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
                "custom_topic": item.get("custom_topic"),
                "is_hidden": bool(item.get("is_hidden")),
                "opened_count": opened.get(item["id"], 0),
                "completed_count": completed.get(item["id"], 0),
            }
            for item in self._ordered()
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
        for resource in self._ordered():
            if resource.get("is_hidden"):
                continue
            row = progress.get(resource["id"]) or {}
            items.append(
                {
                    "id": resource["id"],
                    "title": resource.get("title"),
                    "description": resource.get("description"),
                    "video_play_url": self._play_url(resource.get("video_path")),
                    "topic": resource.get("topic"),
                    "custom_topic": resource.get("custom_topic"),
                    "order": resource.get("order"),
                    "status": _status_of(row),
                    "opened_at": row.get("opened_at"),
                    "completed_at": row.get("completed_at"),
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
