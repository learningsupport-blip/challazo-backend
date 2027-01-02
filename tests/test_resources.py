"""Resources: Super Admin management, the student list and progress."""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.models.resource_model import ResourceCreateRequest
from app.models.user_model import CurrentUser
from app.services.activity_log_service import describe_operation
from app.services.app_settings_service import WIPEABLE_COLLECTIONS
from app.services.resource_service import ResourceService

YT = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
DRIVE = "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/view"
LINK_ERROR = "Enter a YouTube or Google Drive video link."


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


def _body(title: str, **extra):
    return {"title": title, "video_url": YT, "topic": "problem_discovery", **extra}


def _service() -> ResourceService:
    return ResourceService(firebase=FakeFirebase())


def test_create_list_edit_and_delete():
    service = _service()
    with _client(service, SUPER) as client:
        first = client.post("/admin/resources", json=_body("  Find a problem  "))
        second = client.post(
            "/admin/resources",
            json={
                "title": "Pitch it",
                "description": "Three minutes",
                "video_url": DRIVE,
                "topic": "pitching_storytelling",
            },
        )
        listed = client.get("/admin/resources")
        first_id = first.json()["id"]
        edited = client.patch(
            f"/admin/resources/{first_id}",
            json={"title": "Find a real problem", "video_url": DRIVE, "description": "Short"},
        )
        cleared = client.patch(f"/admin/resources/{first_id}", json={"description": ""})
        deleted = client.delete(f"/admin/resources/{first_id}")
        missing_edit = client.patch(f"/admin/resources/{first_id}", json={"title": "x"})
        missing_delete = client.delete(f"/admin/resources/{first_id}")
        after = client.get("/admin/resources")

    assert first.status_code == 201
    created = first.json()
    assert created["title"] == "Find a problem"
    assert created["video_provider"] == "youtube"
    assert created["video_id"] == "dQw4w9WgXcQ"
    assert created["is_hidden"] is False
    assert created["order"] == 1
    assert created["created_by"] == "super_admin-1"
    assert second.json()["order"] == 2
    assert second.json()["video_provider"] == "drive"
    assert [item["title"] for item in listed.json()] == ["Find a problem", "Pitch it"]

    assert edited.status_code == 200
    assert edited.json()["title"] == "Find a real problem"
    assert edited.json()["video_provider"] == "drive"
    assert edited.json()["video_id"] == "1AbCdEfGhIjKlMnOpQrStUvWxYz"
    assert edited.json()["topic"] == "problem_discovery"
    assert cleared.json()["description"] is None

    assert deleted.json() == {"message": "Resource deleted successfully"}
    assert missing_edit.status_code == 404
    assert missing_delete.status_code == 404
    assert [item["title"] for item in after.json()] == ["Pitch it"]


def test_wrong_link_and_topic_are_refused():
    service = _service()
    with _client(service, SUPER) as client:
        bad_link = client.post(
            "/admin/resources",
            json=_body("x", video_url="https://youtube.com.evil.com/watch?v=dQw4w9WgXcQ"),
        )
        created = client.post("/admin/resources", json=_body("ok")).json()
        bad_edit = client.patch(
            f"/admin/resources/{created['id']}", json={"video_url": "https://vimeo.com/1"}
        )
        bad_topic = client.post("/admin/resources", json=_body("x", topic="usp"))
        too_long = client.post("/admin/resources", json=_body("x" * 151))
        no_title = client.post("/admin/resources", json=_body("   "))

    assert bad_link.status_code == 400
    assert bad_link.json()["detail"] == LINK_ERROR
    assert bad_edit.status_code == 400
    assert bad_edit.json()["detail"] == LINK_ERROR
    assert bad_topic.status_code == 422
    assert too_long.status_code == 422
    assert no_title.status_code == 422
    assert len(service.list_resources()) == 1


def test_reorder_needs_every_id_once():
    service = _service()
    with _client(service, SUPER) as client:
        ids = [client.post("/admin/resources", json=_body(t)).json()["id"] for t in "ABC"]
        moved = client.put("/admin/resources/order", json={"ids": [ids[2], ids[0], ids[1]]})
        missing = client.put("/admin/resources/order", json={"ids": ids[:2]})
        repeated = client.put("/admin/resources/order", json={"ids": [ids[0], ids[0], ids[1]]})
        unknown = client.put("/admin/resources/order", json={"ids": [*ids[:2], "nope"]})
        after_new = client.post("/admin/resources", json=_body("D")).json()

    assert moved.status_code == 200
    assert [item["title"] for item in moved.json()] == ["C", "A", "B"]
    assert [item["order"] for item in moved.json()] == [1, 2, 3]
    for response in (missing, repeated, unknown):
        assert response.status_code == 400
    assert after_new["order"] == 4
    assert [item["title"] for item in service.list_resources()] == ["C", "A", "B", "D"]


def test_topics_list():
    with _client(_service(), SUPER) as client:
        topics = client.get("/admin/resources/topics").json()

    assert len(topics) == 9
    assert topics[0] == {"key": "hackathon_fundamentals", "name": "Hackathon Fundamentals"}
    assert topics[-1]["key"] == "documentation_submission"


def test_only_super_admin_can_manage():
    service = _service()
    resource = service.create_resource(ResourceCreateRequest(**_body("A")), "super_admin-1")
    calls = [
        ("get", "/admin/resources", None),
        ("post", "/admin/resources", _body("B")),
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


def test_student_list_hides_hidden_and_keeps_order():
    service = _service()
    with _client(service, SUPER) as client:
        ids = [client.post("/admin/resources", json=_body(t)).json()["id"] for t in "ABC"]
        client.patch(f"/admin/resources/{ids[1]}", json={"is_hidden": True})
        client.put("/admin/resources/order", json={"ids": [ids[2], ids[1], ids[0]]})
        admin_list = client.get("/admin/resources").json()

    with _client(service, STUDENT) as client:
        listed = client.get("/resources")
        hidden = client.post(f"/resources/{ids[1]}/progress", json={"status": "opened"})
        missing = client.post("/resources/nope/progress", json={"status": "opened"})

    assert len(admin_list) == 3
    assert listed.status_code == 200
    assert [item["title"] for item in listed.json()] == ["C", "A"]
    assert {item["status"] for item in listed.json()} == {"not_started"}
    assert "is_hidden" not in listed.json()[0]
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
        resource_id = client.post("/admin/resources", json=_body("A")).json()["id"]
        listed = client.get("/resources")
        progress = client.post(f"/resources/{resource_id}/progress", json={"status": "opened"})

    assert listed.status_code == 403
    assert progress.status_code == 403


def test_progress_opened_then_completed_and_never_undone():
    service = _service()
    with _client(service, SUPER) as client:
        first = client.post("/admin/resources", json=_body("A")).json()["id"]
        second = client.post("/admin/resources", json=_body("B")).json()["id"]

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
        first = client.post("/admin/resources", json=_body("A")).json()["id"]
        second = client.post("/admin/resources", json=_body("B")).json()["id"]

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
