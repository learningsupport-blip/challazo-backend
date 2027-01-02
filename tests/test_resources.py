"""Resources: Super Admin management, uploaded videos, the student list and progress."""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.models.resource_model import ResourceCreateRequest
from app.models.user_model import CurrentUser
from app.services.activity_log_service import describe_operation
from app.services.app_settings_service import WIPEABLE_COLLECTIONS
from app.services.resource_service import ResourceService

BUCKET = "test-bucket"


class FakeFirebase:
    """In-memory Firestore with just what ResourceService uses."""

    def __init__(self):
        self.data: dict[str, dict[str, dict]] = {}

    def _coll(self, name):
        return self.data.setdefault(name, {})

    def get_collection(self, name):
        return [{"id": doc_id, **doc} for doc_id, doc in self._coll(name).items()]

    def query_collection(self, name, field, operator, value):
        assert operator == "=="
        return [item for item in self.get_collection(name) if item.get(field) == value]

    def get_document(self, name, doc_id):
        doc = self._coll(name).get(doc_id)
        return dict(doc) if doc is not None else None

    def set_document(self, name, doc_id, data):
        self._coll(name)[doc_id] = dict(data)
        return True

    def update_document(self, name, doc_id, data):
        self._coll(name)[doc_id].update(data)
        return True

    def delete_document(self, name, doc_id):
        self._coll(name).pop(doc_id, None)
        return True

    def batch_write(self, operations):
        for op in operations:
            assert op["type"] == "update"
            self.update_document(op["collection"], op["document_id"], op["data"])
        return True


class FakeBlob:
    def __init__(self, storage, bucket, name):
        self.storage = storage
        self.key = (bucket, name)
        self.size = None

    def exists(self):
        return self.key in self.storage.objects

    def reload(self):
        self.size = self.storage.objects[self.key]

    def delete(self):
        del self.storage.objects[self.key]

    def generate_signed_url(self, version, expiration, method, content_type=None):
        bucket, name = self.key
        return f"https://storage.example/{bucket}/{name}?method={method}&sig=x"


class FakeStorage:
    """In-memory bucket: ``objects`` maps (bucket, name) to size."""

    def __init__(self):
        self.objects: dict[tuple[str, str], int] = {}

    def bucket(self, bucket_name):
        storage = self

        class _Bucket:
            def blob(self, name):
                return FakeBlob(storage, bucket_name, name)

        return _Bucket()

    def put(self, object_name, size=5_000_000):
        self.objects[(BUCKET, object_name)] = size


def _user(role: str, user_id: str | None = None, university_id: str | None = None):
    return CurrentUser(
        user_id=user_id or f"{role}-1",
        email=f"{role}@example.com",
        role=role,
        name=role.title(),
        university_id=university_id,
        approval_status="approved",
    )


SUPER = _user("super_admin")
STUDENT = _user("student", "student-1", "uni-a")


@contextmanager
def _client(service: ResourceService, as_user: CurrentUser):
    from app.dependencies import get_resource_service
    from app.main import app
    from app.middleware.auth_middleware import get_current_user

    app.dependency_overrides[get_current_user] = lambda: as_user
    app.dependency_overrides[get_resource_service] = lambda: service
    try:
        with (
            patch("app.main.DatabaseSeeder") as seeder_cls,
            patch("app.dependencies.init_app_container", return_value=MagicMock()),
        ):
            seeder_cls.return_value.seed_all.return_value = True
            yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _service() -> ResourceService:
    return ResourceService(
        firebase=FakeFirebase(), storage_client=FakeStorage(), bucket_name=BUCKET
    )


def _upload(client, service, filename="lesson.mp4") -> str:
    """Ask for an upload URL, 'PUT' the file, and return the video_path."""
    plan = client.post(
        "/admin/resources/upload-url",
        json={"filename": filename, "content_type": "video/mp4", "size": 5_000_000},
    ).json()
    service.storage_client.put(plan["object_name"])
    return plan["video_path"]


def _body(title: str, video_path: str, **extra):
    return {"title": title, "video_path": video_path, "topic": "problem_discovery", **extra}


def _add(client, service, title: str, **extra) -> dict:
    response = client.post("/admin/resources", json=_body(title, _upload(client, service), **extra))
    assert response.status_code == 201, response.json()
    return response.json()


def test_upload_url_uses_demo_video_rules():
    service = _service()
    with _client(service, SUPER) as client:
        good = client.post(
            "/admin/resources/upload-url",
            json={"filename": "Lesson 1.MOV", "content_type": "video/quicktime", "size": 1024},
        )
        by_name = client.post(
            "/admin/resources/upload-url",
            json={"filename": "clip.webm", "content_type": "application/octet-stream", "size": 10},
        )
        wrong_type = client.post(
            "/admin/resources/upload-url",
            json={"filename": "notes.pdf", "content_type": "application/pdf", "size": 10},
        )
        too_big = client.post(
            "/admin/resources/upload-url",
            json={"filename": "a.mp4", "content_type": "video/mp4", "size": 501 * 1024 * 1024},
        )
        empty = client.post(
            "/admin/resources/upload-url",
            json={"filename": "a.mp4", "content_type": "video/mp4", "size": 0},
        )

    assert good.status_code == 200
    plan = good.json()
    assert plan["object_name"].startswith("resources/")
    assert plan["object_name"].endswith("/video.mov")
    assert plan["video_path"] == f"gs://{BUCKET}/{plan['object_name']}"
    assert "method=PUT" in plan["upload_url"]
    assert plan["required_headers"] == {"Content-Type": "video/quicktime"}
    assert plan["max_upload_bytes"] == 500 * 1024 * 1024
    assert by_name.json()["object_name"].endswith("/video.webm")
    assert wrong_type.status_code == 400
    assert "Unsupported video format" in wrong_type.json()["detail"]
    assert too_big.status_code == 413
    assert empty.status_code == 400


def test_create_list_edit_and_delete_with_videos():
    service = _service()
    storage = service.storage_client
    with _client(service, SUPER) as client:
        first = _add(client, service, "  Find a problem  ")
        second = _add(client, service, "Pitch it", description="Three minutes")
        listed = client.get("/admin/resources").json()

        old_object = first["video_path"].split(f"gs://{BUCKET}/", 1)[1]
        new_path = _upload(client, service)
        edited = client.patch(
            f"/admin/resources/{first['id']}",
            json={"title": "Find a real problem", "video_path": new_path, "description": "Short"},
        )
        cleared = client.patch(f"/admin/resources/{first['id']}", json={"description": ""})
        deleted = client.delete(f"/admin/resources/{first['id']}")
        missing_edit = client.patch(f"/admin/resources/{first['id']}", json={"title": "x"})
        missing_delete = client.delete(f"/admin/resources/{first['id']}")
        after = client.get("/admin/resources").json()

    assert first["title"] == "Find a problem"
    assert first["order"] == 1
    assert first["is_hidden"] is False
    assert first["created_by"] == "super_admin-1"
    assert first["video_path"].startswith(f"gs://{BUCKET}/resources/")
    assert "method=GET" in first["video_play_url"]
    assert second["order"] == 2
    assert [item["title"] for item in listed] == ["Find a problem", "Pitch it"]
    assert all("method=GET" in item["video_play_url"] for item in listed)

    assert edited.status_code == 200
    assert edited.json()["title"] == "Find a real problem"
    assert edited.json()["video_path"] == new_path
    assert (BUCKET, old_object) not in storage.objects
    assert cleared.json()["description"] is None

    new_object = new_path.split(f"gs://{BUCKET}/", 1)[1]
    assert deleted.json() == {"message": "Resource deleted successfully"}
    assert (BUCKET, new_object) not in storage.objects
    assert missing_edit.status_code == 404
    assert missing_delete.status_code == 404
    assert [item["title"] for item in after] == ["Pitch it"]


def test_video_path_must_be_an_uploaded_resource_video():
    service = _service()
    with _client(service, SUPER) as client:
        plan = client.post(
            "/admin/resources/upload-url",
            json={"filename": "a.mp4", "content_type": "video/mp4", "size": 100},
        ).json()
        not_uploaded = client.post("/admin/resources", json=_body("A", plan["video_path"]))
        service.storage_client.put(plan["object_name"])
        other_bucket = client.post(
            "/admin/resources",
            json=_body("A", f"gs://other-bucket/{plan['object_name']}"),
        )
        service.storage_client.put("submissions/s1/sub1/video.mp4")
        outside = client.post(
            "/admin/resources", json=_body("A", f"gs://{BUCKET}/submissions/s1/sub1/video.mp4")
        )
        service.storage_client.put("resources/abc/notes.pdf")
        not_video = client.post("/admin/resources", json=_body("A", "resources/abc/notes.pdf"))
        by_object_name = client.post("/admin/resources", json=_body("A", plan["object_name"]))
        reused = client.post("/admin/resources", json=_body("B", plan["video_path"]))
        kept = client.patch(
            f"/admin/resources/{by_object_name.json()['id']}",
            json={"video_path": f"gs://{BUCKET}/resources/nope/video.mp4"},
        )
        same_again = client.patch(
            f"/admin/resources/{by_object_name.json()['id']}",
            json={"video_path": plan["video_path"]},
        )

    assert not_uploaded.status_code == 400
    assert "not been uploaded" in not_uploaded.json()["detail"]
    assert other_bucket.status_code == 400
    assert outside.status_code == 400
    assert not_video.status_code == 400
    assert by_object_name.status_code == 201
    assert by_object_name.json()["video_path"] == plan["video_path"]
    assert reused.status_code == 409
    assert kept.status_code == 400
    assert same_again.status_code == 200
    assert (BUCKET, plan["object_name"]) in service.storage_client.objects
    assert len(service.list_resources()) == 1


def test_other_topic_needs_a_custom_topic():
    service = _service()
    with _client(service, SUPER) as client:
        path = _upload(client, service)
        no_custom = client.post("/admin/resources", json=_body("A", path, topic="other"))
        blank_custom = client.post(
            "/admin/resources", json=_body("A", path, topic="other", custom_topic="   ")
        )
        fixed_with_custom = client.post(
            "/admin/resources", json=_body("A", path, custom_topic="Teamwork")
        )
        too_long = client.post(
            "/admin/resources", json=_body("A", path, topic="other", custom_topic="x" * 61)
        )
        unknown = client.post("/admin/resources", json=_body("A", path, topic="usp"))
        created = client.post(
            "/admin/resources", json=_body("A", path, topic="other", custom_topic=" Teamwork ")
        )
        resource_id = created.json()["id"]
        renamed = client.patch(f"/admin/resources/{resource_id}", json={"custom_topic": "Design"})
        emptied = client.patch(f"/admin/resources/{resource_id}", json={"custom_topic": ""})
        to_fixed = client.patch(f"/admin/resources/{resource_id}", json={"topic": "demo"})
        fixed = client.patch(f"/admin/resources/{resource_id}", json={"topic": "solution_ideation"})
        custom_on_fixed = client.patch(
            f"/admin/resources/{resource_id}", json={"custom_topic": "Teamwork"}
        )
        back_to_other = client.patch(f"/admin/resources/{resource_id}", json={"topic": "other"})
        other_again = client.patch(
            f"/admin/resources/{resource_id}", json={"topic": "other", "custom_topic": "Ops"}
        )
        topics = client.get("/admin/resources/topics").json()

    assert no_custom.status_code == 400
    assert blank_custom.status_code == 400
    assert fixed_with_custom.status_code == 400
    assert too_long.status_code == 422
    assert unknown.status_code == 422
    assert created.status_code == 201
    assert created.json()["topic"] == "other"
    assert created.json()["custom_topic"] == "Teamwork"
    assert renamed.json()["custom_topic"] == "Design"
    assert emptied.status_code == 400
    assert to_fixed.status_code == 422
    assert fixed.json()["topic"] == "solution_ideation"
    assert fixed.json()["custom_topic"] is None
    assert custom_on_fixed.status_code == 400
    assert back_to_other.status_code == 400
    assert other_again.json()["custom_topic"] == "Ops"

    assert len(topics) == 10
    assert topics[0] == {"key": "hackathon_fundamentals", "name": "Hackathon Fundamentals"}
    assert topics[-1] == {"key": "other", "name": "Other"}


def test_reorder_needs_every_id_once():
    service = _service()
    with _client(service, SUPER) as client:
        ids = [_add(client, service, t)["id"] for t in "ABC"]
        moved = client.put("/admin/resources/order", json={"ids": [ids[2], ids[0], ids[1]]})
        missing = client.put("/admin/resources/order", json={"ids": ids[:2]})
        repeated = client.put("/admin/resources/order", json={"ids": [ids[0], ids[0], ids[1]]})
        unknown = client.put("/admin/resources/order", json={"ids": [*ids[:2], "nope"]})
        after_new = _add(client, service, "D")

    assert moved.status_code == 200
    assert [item["title"] for item in moved.json()] == ["C", "A", "B"]
    assert [item["order"] for item in moved.json()] == [1, 2, 3]
    for response in (missing, repeated, unknown):
        assert response.status_code == 400
    assert after_new["order"] == 4
    assert [item["title"] for item in service.list_resources()] == ["C", "A", "B", "D"]


def test_broken_resource_doc_is_skipped(caplog):
    service = _service()
    with _client(service, SUPER) as client:
        good = _add(client, service, "Good")
    # An old doc from the link version: no video_path.
    service.firebase.set_document(
        "resources",
        "old-link",
        {"title": "Old", "video_url": "https://youtu.be/x", "topic": "problem_discovery"},
    )

    with caplog.at_level("WARNING", logger="app.services.resource_service"):
        with _client(service, SUPER) as client:
            admin_list = client.get("/admin/resources")
            counts = client.get("/admin/resources/progress")
            reordered = client.put("/admin/resources/order", json={"ids": [good["id"]]})
        with _client(service, STUDENT) as client:
            student_list = client.get("/resources")

    for response in (admin_list, counts, reordered, student_list):
        assert response.status_code == 200, response.json()
    assert [item["id"] for item in admin_list.json()] == [good["id"]]
    assert [item["id"] for item in student_list.json()] == [good["id"]]
    assert [row["resource_id"] for row in counts.json()] == [good["id"]]
    assert [item["id"] for item in reordered.json()] == [good["id"]]
    assert "Skipping unreadable resource old-link" in caplog.text


def test_only_super_admin_can_manage():
    service = _service()
    service.storage_client.put("resources/r1/video.mp4")
    resource = service.create_resource(
        ResourceCreateRequest(**_body("A", "resources/r1/video.mp4")), "super_admin-1"
    )
    calls = [
        ("get", "/admin/resources", None),
        ("post", "/admin/resources", _body("B", "resources/r1/video.mp4")),
        ("post", "/admin/resources/upload-url", {"filename": "a.mp4", "size": 10}),
        ("patch", f"/admin/resources/{resource['id']}", {"is_hidden": True}),
        ("delete", f"/admin/resources/{resource['id']}", None),
        ("put", "/admin/resources/order", {"ids": [resource["id"]]}),
        ("get", "/admin/resources/progress", None),
        ("get", "/admin/resources/topics", None),
    ]
    custom = _user("custom")
    custom.permissions = ["themes", "requirements", "resources"]
    for user in (_user("admin"), _user("evaluator"), STUDENT, custom):
        with _client(service, user) as client:
            for method, path, body in calls:
                kwargs = {"json": body} if body is not None else {}
                response = getattr(client, method)(path, **kwargs)
                assert response.status_code == 403, (user.role, method, path)

    assert service.get_resource(resource["id"])["is_hidden"] is False
    assert len(service.list_resources()) == 1
    assert (BUCKET, "resources/r1/video.mp4") in service.storage_client.objects


def test_student_list_hides_hidden_keeps_order_and_no_bucket_path():
    service = _service()
    with _client(service, SUPER) as client:
        ids = [_add(client, service, t)["id"] for t in "ABC"]
        client.patch(f"/admin/resources/{ids[1]}", json={"is_hidden": True})
        client.put("/admin/resources/order", json={"ids": [ids[2], ids[1], ids[0]]})
        admin_list = client.get("/admin/resources").json()

    with _client(service, STUDENT) as client:
        listed = client.get("/resources")
        hidden = client.post(f"/resources/{ids[1]}/progress", json={"status": "opened"})
        missing = client.post("/resources/nope/progress", json={"status": "opened"})

    assert len(admin_list) == 3
    assert listed.status_code == 200
    items = listed.json()
    assert [item["title"] for item in items] == ["C", "A"]
    assert {item["status"] for item in items} == {"not_started"}
    assert all("method=GET" in item["video_play_url"] for item in items)
    assert "video_path" not in items[0]
    assert "is_hidden" not in items[0]
    assert "gs://" not in listed.text
    assert hidden.status_code == 404
    assert missing.status_code == 404

    with _client(service, SUPER) as client:
        client.patch(f"/admin/resources/{ids[1]}", json={"is_hidden": False})
    with _client(service, STUDENT) as client:
        shown = client.get("/resources").json()
    assert [item["title"] for item in shown] == ["C", "B", "A"]


def test_student_routes_are_students_only():
    service = _service()
    with _client(service, SUPER) as client:
        resource_id = _add(client, service, "A")["id"]
        listed = client.get("/resources")
        progress = client.post(f"/resources/{resource_id}/progress", json={"status": "opened"})

    assert listed.status_code == 403
    assert progress.status_code == 403


def test_progress_opened_then_completed_and_never_undone():
    service = _service()
    with _client(service, SUPER) as client:
        first = _add(client, service, "A")["id"]
        second = _add(client, service, "B")["id"]

    with _client(service, STUDENT) as client:
        opened = client.post(f"/resources/{first}/progress", json={"status": "opened"})
        completed = client.post(f"/resources/{first}/progress", json={"status": "completed"})
        reopened = client.post(f"/resources/{first}/progress", json={"status": "opened"})
        straight = client.post(f"/resources/{second}/progress", json={"status": "completed"})
        bad = client.post(f"/resources/{second}/progress", json={"status": "not_started"})
        listed = client.get("/resources").json()

    assert opened.status_code == 200
    assert opened.json()["status"] == "opened"
    assert opened.json()["completed_at"] is None
    assert completed.json()["status"] == "completed"
    assert completed.json()["opened_at"] == opened.json()["opened_at"]
    assert reopened.json()["status"] == "completed"
    assert reopened.json()["completed_at"] == completed.json()["completed_at"]
    assert straight.json()["status"] == "completed"
    assert straight.json()["opened_at"]
    assert bad.status_code == 422
    assert [item["status"] for item in listed] == ["completed", "completed"]

    stored = service.firebase.get_document("resource_progress", f"student-1_{first}")
    assert stored["user_id"] == "student-1"
    assert stored["resource_id"] == first
    assert stored["university_id"] == "uni-a"
    assert stored["opened_at"] and stored["completed_at"]


def test_progress_counts_with_university_filter():
    service = _service()
    with _client(service, SUPER) as client:
        first = _add(client, service, "A")["id"]
        second = _add(client, service, "B")["id"]

    students = [
        _user("student", "s1", "uni-a"),
        _user("student", "s2", "uni-a"),
        _user("student", "s3", "uni-b"),
    ]
    steps = [
        (students[0], first, "completed"),
        (students[1], first, "opened"),
        (students[2], first, "opened"),
        (students[2], first, "completed"),
        (students[2], second, "opened"),
    ]
    for user, resource_id, step in steps:
        with _client(service, user) as client:
            response = client.post(f"/resources/{resource_id}/progress", json={"status": step})
            assert response.status_code == 200

    with _client(service, SUPER) as client:
        everyone = client.get("/admin/resources/progress").json()
        uni_a = client.get("/admin/resources/progress", params={"university_id": "uni-a"}).json()
        nobody = client.get("/admin/resources/progress", params={"university_id": "uni-z"}).json()

    counts = {row["title"]: (row["opened_count"], row["completed_count"]) for row in everyone}
    assert counts == {"A": (3, 2), "B": (1, 0)}
    counts_a = {row["title"]: (row["opened_count"], row["completed_count"]) for row in uni_a}
    assert counts_a == {"A": (2, 1), "B": (0, 0)}
    assert [(row["opened_count"], row["completed_count"]) for row in nobody] == [(0, 0), (0, 0)]
    assert everyone[0]["resource_id"] == first


def test_activity_log_labels():
    assert describe_operation("POST", "/admin/resources") == ("Resources", "Created a resource")
    assert describe_operation("POST", "/admin/resources/upload-url") == (
        "Resources",
        "Started a resource video upload",
    )
    assert describe_operation("PATCH", "/admin/resources/r1") == (
        "Resources",
        "Updated a resource",
    )
    assert describe_operation("DELETE", "/admin/resources/r1") == (
        "Resources",
        "Deleted a resource",
    )
    assert describe_operation("PUT", "/admin/resources/order") == (
        "Resources",
        "Reordered resources",
    )
    assert describe_operation("GET", "/admin/resources/progress") == (
        "Resources",
        "Viewed resources",
    )


def test_reset_database_wipes_resources():
    assert "resources" in WIPEABLE_COLLECTIONS
    assert "resource_progress" in WIPEABLE_COLLECTIONS
