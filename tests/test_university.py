"""Admin university catalogue and student-register dropdown labels."""

import pytest
from pydantic import ValidationError

from app.exceptions import ConflictError, NotFoundError
from app.models.university_model import (
    BatchCreateRequest,
    BatchUpdateRequest,
    UniversityCreateRequest,
    UniversityUpdateRequest,
    university_display_label,
)
from app.services.university_service import UniversityService


class FakeFirebase:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], dict] = {}

    def set_document(self, collection, document_id, data):
        self.store[(collection, document_id)] = dict(data)
        return True

    def get_document(self, collection, document_id):
        doc = self.store.get((collection, document_id))
        return dict(doc) if doc is not None else None

    def get_collection(self, collection):
        return [
            {"id": doc_id, **data}
            for (coll, doc_id), data in self.store.items()
            if coll == collection
        ]

    def update_document(self, collection, document_id, data):
        current = self.store[(collection, document_id)]
        current.update(data)
        return True

    def delete_document(self, collection, document_id):
        self.store.pop((collection, document_id), None)
        return True


def _service() -> tuple[UniversityService, FakeFirebase]:
    firebase = FakeFirebase()
    return UniversityService(firebase=firebase), firebase


def test_display_label_is_name_with_location():
    assert university_display_label("NIAT", "Hyderabad") == "NIAT, Hyderabad"


def test_new_university_defaults_to_niat_and_can_be_non_niat():
    service, firebase = _service()
    niat = service.create_university(
        UniversityCreateRequest(name="NIAT", location="Hyderabad", total_students=120),
        created_by="admin-1",
    )
    other = service.create_university(
        UniversityCreateRequest(
            name="Other University",
            location="All location",
            college_type="Non NIAT",
        ),
        created_by="admin-1",
    )
    assert niat["college_type"] == "NIAT"
    assert niat["total_students"] == 120
    assert other["college_type"] == "Non NIAT"
    assert other["total_students"] is None
    stored = firebase.get_document("universities", other["id"])
    assert stored["college_type"] == "Non NIAT"

    changed = service.update_university(
        niat["id"],
        UniversityUpdateRequest(college_type="Non NIAT"),
    )
    assert changed["college_type"] == "Non NIAT"
    assert changed["total_students"] is None


def test_university_without_college_type_is_treated_as_niat():
    service, firebase = _service()
    firebase.set_document(
        "universities",
        "legacy",
        {
            "name": "NIAT",
            "location": "KKH",
            "created_by": "admin",
            "created_at": "",
            "updated_at": "",
        },
    )
    loaded = service.get_university("legacy")
    assert loaded is not None
    assert loaded["college_type"] == "NIAT"


def test_create_and_list_sorted_by_name():
    service, _ = _service()
    service.create_university(
        UniversityCreateRequest(name="Osmania University", location="Hyderabad", total_students=80),
        created_by="admin-1",
    )
    service.create_university(
        UniversityCreateRequest(name="Anna University", location="Chennai", total_students=90),
        created_by="admin-1",
    )
    listed = service.list_universities()
    assert [item["name"] for item in listed] == ["Anna University", "Osmania University"]
    assert listed[0]["display_label"] == "Anna University, Chennai"
    assert listed[1]["location"] == "Hyderabad"


def test_create_rejects_duplicate_name_and_location():
    service, _ = _service()
    service.create_university(
        UniversityCreateRequest(name="NIAT", location="Hyderabad", total_students=120),
        created_by="admin-1",
    )
    with pytest.raises(ConflictError) as exc:
        service.create_university(
            UniversityCreateRequest(name="niat", location="hyderabad", total_students=120),
            created_by="admin-1",
        )
    assert exc.value.code == "UNIVERSITY_EXISTS"


def test_same_name_different_location_is_allowed():
    service, _ = _service()
    first = service.create_university(
        UniversityCreateRequest(name="NIAT", location="Hyderabad", total_students=120),
        created_by="admin-1",
    )
    second = service.create_university(
        UniversityCreateRequest(name="NIAT", location="Bengaluru", total_students=60),
        created_by="admin-1",
    )
    assert first["id"] != second["id"]
    assert second["display_label"] == "NIAT, Bengaluru"


def test_update_and_delete():
    service, firebase = _service()
    created = service.create_university(
        UniversityCreateRequest(name="NIAT", location="Hyderabad", total_students=120),
        created_by="admin-1",
    )
    updated = service.update_university(
        created["id"],
        UniversityUpdateRequest(location="Pune"),
    )
    assert updated["display_label"] == "NIAT, Pune"
    assert service.delete_university(created["id"]) is True
    assert firebase.get_document("universities", created["id"]) is None
    assert service.delete_university(created["id"]) is False


def test_update_missing_university():
    service, _ = _service()
    with pytest.raises(NotFoundError) as exc:
        service.update_university(
            "missing",
            UniversityUpdateRequest(name="NIAT"),
        )
    assert exc.value.code == "UNKNOWN_UNIVERSITY"


def test_batches_are_scoped_to_one_university():
    service, _ = _service()
    niat = service.create_university(
        UniversityCreateRequest(name="NIAT", location="Hyderabad", total_students=120),
        created_by="admin-1",
    )
    other = service.create_university(
        UniversityCreateRequest(name="Anna University", location="Chennai", total_students=90),
        created_by="admin-1",
    )
    first = service.create_batch(
        niat["id"],
        BatchCreateRequest(name="2024-2028", total_students=40),
        created_by="admin-1",
    )
    service.create_batch(
        other["id"],
        BatchCreateRequest(name="2024-2028", total_students=40),
        created_by="admin-1",
    )

    listed = service.list_batches(niat["id"])
    assert [item["name"] for item in listed] == ["2024-2028"]
    assert listed[0]["university_id"] == niat["id"]
    assert listed[0]["id"] == first["id"]

    with pytest.raises(ConflictError) as duplicate:
        service.create_batch(
            niat["id"],
            BatchCreateRequest(name="2024-2028", total_students=40),
            created_by="admin-1",
        )
    assert duplicate.value.code == "BATCH_EXISTS"

    with pytest.raises(ConflictError) as mismatch:
        service.require_batch_for_university(first["id"], other["id"])
    assert mismatch.value.code == "BATCH_UNIVERSITY_MISMATCH"

    renamed = service.update_batch(
        niat["id"],
        first["id"],
        BatchUpdateRequest(name="2025-2029"),
    )
    assert renamed["name"] == "2025-2029"
    assert renamed["total_students"] == 40
    strengthened = service.update_batch(
        niat["id"],
        first["id"],
        BatchUpdateRequest(name="2025-2029", total_students=55),
    )
    assert strengthened["total_students"] == 55
    assert service.delete_university(niat["id"]) is True
    assert service.get_batch(first["id"]) is None
    assert len(service.list_batches(other["id"])) == 1


def test_require_university():
    service, _ = _service()
    created = service.create_university(
        UniversityCreateRequest(name="NIAT", location="Hyderabad", total_students=120),
        created_by="admin-1",
    )
    found = service.require_university(created["id"])
    assert found["id"] == created["id"]
    with pytest.raises(NotFoundError) as exc:
        service.require_university("nope")
    assert exc.value.code == "UNKNOWN_UNIVERSITY"


def test_niat_total_students_is_optional_and_non_niat_rejects_it():
    assert UniversityCreateRequest(name="NIAT", location="Hyderabad").total_students is None
    with pytest.raises(ValidationError):
        UniversityCreateRequest(
            name="Other",
            location="City",
            college_type="Non NIAT",
            total_students=10,
        )

    service, _ = _service()
    created = service.create_university(
        UniversityCreateRequest(name="NIAT", location="Pune", total_students=200),
        created_by="admin-1",
    )
    switched = service.update_university(
        created["id"],
        UniversityUpdateRequest(total_students=250),
    )
    assert switched["total_students"] == 250


def test_batch_stores_strength():
    service, _ = _service()
    university = service.create_university(
        UniversityCreateRequest(name="NIAT", location="Hyderabad", total_students=120),
        created_by="admin-1",
    )
    batch = service.create_batch(
        university["id"],
        BatchCreateRequest(name="2026-2030", total_students=36),
        created_by="admin-1",
    )
    assert batch["total_students"] == 36


def test_create_with_only_name_and_location_is_niat_without_headcount():
    service, firebase = _service()
    created = service.create_university(
        UniversityCreateRequest(name="NIAT", location="Chennai"),
        created_by="admin-1",
    )
    assert created["college_type"] == "NIAT"
    assert created["total_students"] is None
    stored = firebase.get_document("universities", created["id"])
    assert stored["college_type"] == "NIAT"
    assert "total_students" not in stored


def test_old_body_with_total_students_still_works():
    service, firebase = _service()
    created = service.create_university(
        UniversityCreateRequest(
            name="NIAT", location="Hyderabad", college_type="NIAT", total_students=120
        ),
        created_by="admin-1",
    )
    assert created["total_students"] == 120
    assert firebase.get_document("universities", created["id"])["total_students"] == 120


def test_update_with_only_name_or_location():
    service, firebase = _service()
    bare = service.create_university(
        UniversityCreateRequest(name="NIAT", location="Chennai"),
        created_by="admin-1",
    )
    renamed = service.update_university(bare["id"], UniversityUpdateRequest(name="NIAT South"))
    assert renamed["name"] == "NIAT South"
    assert renamed["location"] == "Chennai"
    assert renamed["college_type"] == "NIAT"
    assert renamed["total_students"] is None
    moved = service.update_university(bare["id"], UniversityUpdateRequest(location="Madurai"))
    assert moved["location"] == "Madurai"
    assert moved["total_students"] is None

    # An existing campus keeps its stored headcount when only name/location change.
    counted = service.create_university(
        UniversityCreateRequest(name="NIAT", location="Pune", total_students=200),
        created_by="admin-1",
    )
    edited = service.update_university(
        counted["id"], UniversityUpdateRequest(name="NIAT West", location="Pune City")
    )
    assert (edited["name"], edited["location"]) == ("NIAT West", "Pune City")
    assert edited["total_students"] == 200
    assert firebase.get_document("universities", counted["id"])["total_students"] == 200

    # A headcount can still be added later, or cleared.
    added = service.update_university(bare["id"], UniversityUpdateRequest(total_students=90))
    assert added["total_students"] == 90
    cleared = service.update_university(bare["id"], UniversityUpdateRequest(total_students=None))
    assert cleared["total_students"] is None


def test_existing_university_without_college_type_or_headcount_still_reads():
    service, firebase = _service()
    firebase.set_document(
        "universities",
        "legacy",
        {"name": "Old Campus", "location": "Vizag", "created_by": "admin-1"},
    )
    item = service.get_university("legacy")
    assert item["college_type"] == "NIAT"
    assert item["total_students"] is None
    updated = service.update_university("legacy", UniversityUpdateRequest(location="Visakhapatnam"))
    assert updated["location"] == "Visakhapatnam"


def test_create_route_accepts_name_and_location_only():
    from fastapi.testclient import TestClient

    from app.dependencies import get_university_service
    from app.main import app
    from app.middleware.auth_middleware import get_admin_user
    from app.models.user_model import CurrentUser

    service, _ = _service()
    app.dependency_overrides[get_university_service] = lambda: service
    app.dependency_overrides[get_admin_user] = lambda: CurrentUser(
        user_id="admin-1", email="a@x.com", role="admin", name="Admin"
    )
    try:
        client = TestClient(app)
        response = client.post("/universities", json={"name": "NIAT", "location": "Chennai"})
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["college_type"] == "NIAT"
        assert body["total_students"] is None
        patched = client.patch(f"/universities/{body['id']}", json={"name": "NIAT Chennai"})
        assert patched.status_code == 200, patched.text
        assert patched.json()["name"] == "NIAT Chennai"
    finally:
        app.dependency_overrides.clear()
