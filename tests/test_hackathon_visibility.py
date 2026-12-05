"""Hackathon Settings: which universities and batches can see a hackathon."""

import pytest

from app.exceptions import ForbiddenError
from app.models.hackathon_model import HackathonVisibilityUpdateRequest
from app.models.user_model import CurrentUser
from app.services.hackathon_service import HackathonService
from app.services.team_service import TeamService
from app.utils.hackathon_visibility import student_can_see, visible_to_viewer


class FakeFirebase:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], dict] = {}

    def set_document(self, collection, document_id, data):
        self.store[(collection, document_id)] = dict(data)
        return True

    def get_document(self, collection, document_id):
        doc = self.store.get((collection, document_id))
        return dict(doc) if doc is not None else None

    def update_document(self, collection, document_id, data):
        self.store[(collection, document_id)].update(data)
        return True

    def query_collection(self, collection, field, operator, value):
        return []

    def get_collection(self, collection):
        return [
            {"id": doc_id, **data}
            for (coll, doc_id), data in self.store.items()
            if coll == collection
        ]


def _student(university_id, batch_id, uid="student-1") -> CurrentUser:
    return CurrentUser(
        user_id=uid,
        email=f"{uid}@example.com",
        role="student",
        name="Student",
        university_id=university_id,
        batch_id=batch_id,
        approval_status="approved",
    )


def _seed() -> FakeFirebase:
    firebase = FakeFirebase()
    firebase.set_document(
        "universities",
        "uni-a",
        {"name": "Alpha", "location": "City"},
    )
    firebase.set_document(
        "universities",
        "uni-b",
        {"name": "Beta", "location": "Town"},
    )
    firebase.set_document(
        "batches",
        "batch-a1",
        {"university_id": "uni-a", "name": "2024"},
    )
    firebase.set_document(
        "batches",
        "batch-b1",
        {"university_id": "uni-b", "name": "2025"},
    )
    firebase.set_document(
        "hackathons",
        "hack-1",
        {"name": "Open", "timeline": []},
    )
    return firebase


def test_missing_visibility_is_open_to_every_student():
    hackathon = {"name": "Legacy"}
    assert student_can_see(hackathon, None, None) is True
    assert student_can_see(hackathon, "uni-a", "batch-a1") is True
    assert visible_to_viewer(hackathon, None) is True


def test_specific_university_and_batch_is_an_intersection():
    firebase = _seed()
    service = HackathonService(firebase=firebase)
    saved = service.set_visibility(
        "hack-1",
        HackathonVisibilityUpdateRequest(
            all_universities=False,
            all_batches=False,
            university_ids=["uni-a", "uni-b"],
            batch_ids=["batch-a1"],
        ),
    )
    assert saved["university_ids"] == ["uni-a", "uni-b"]
    assert saved["batch_ids"] == ["batch-a1"]
    assert len(saved["universities"]) == 2
    assert len(saved["batches"]) == 2

    hackathon = firebase.get_document("hackathons", "hack-1")
    assert student_can_see(hackathon, "uni-a", "batch-a1") is True
    assert student_can_see(hackathon, "uni-b", "batch-b1") is False
    assert student_can_see(hackathon, "uni-a", "batch-b1") is False
    assert visible_to_viewer(hackathon, None) is False


def test_select_all_ignores_ids_and_stays_open():
    firebase = _seed()
    service = HackathonService(firebase=firebase)
    saved = service.set_visibility(
        "hack-1",
        HackathonVisibilityUpdateRequest(
            all_universities=True,
            all_batches=True,
            university_ids=["uni-a"],
            batch_ids=["batch-a1"],
        ),
    )
    assert saved["all_universities"] is True
    assert saved["university_ids"] == []
    assert saved["batch_ids"] == []
    hackathon = firebase.get_document("hackathons", "hack-1")
    assert visible_to_viewer(hackathon, _student("uni-b", "batch-b1")) is True


def test_batch_must_belong_to_a_selected_university():
    firebase = _seed()
    service = HackathonService(firebase=firebase)
    with pytest.raises(ValueError, match="belong to a selected university"):
        service.set_visibility(
            "hack-1",
            HackathonVisibilityUpdateRequest(
                all_universities=False,
                all_batches=False,
                university_ids=["uni-a"],
                batch_ids=["batch-b1"],
            ),
        )


def test_hidden_hackathon_blocks_enrollment():
    firebase = _seed()
    service = HackathonService(firebase=firebase)
    service.set_visibility(
        "hack-1",
        HackathonVisibilityUpdateRequest(
            all_universities=False,
            all_batches=True,
            university_ids=["uni-a"],
        ),
    )
    firebase.update_document(
        "hackathons",
        "hack-1",
        {
            "timeline": [
                {
                    "title": "Round 1",
                    "published": True,
                    "start_date": "2026-01-01",
                    "end_date": "2026-12-31",
                    "max_team_size": 1,
                }
            ]
        },
    )
    teams = TeamService(
        firebase=firebase,
        hackathon_service=service,
        user_service=type(
            "Users",
            (),
            {"get_user": staticmethod(lambda _uid: {"role": "student", "university_id": "uni-b"})},
        )(),
    )
    with pytest.raises(ForbiddenError) as exc:
        teams.enroll_solo("hack-1", 0, _student("uni-b", "batch-b1"))
    assert exc.value.code == "NOT_VISIBLE"
    teams.enroll_solo("hack-1", 0, _student("uni-a", "batch-a1", uid="student-a"))


# ----- Signup V2: product rule ----------------------------------------------


def _product_student(product_id, category, university_id=None, batch_id=None, uid="stu-p"):
    return CurrentUser(
        user_id=uid,
        email=f"{uid}@example.com",
        role="student",
        name="Student",
        university_id=university_id,
        batch_id=batch_id,
        product_id=product_id,
        product_category=category,
        approval_status="approved",
    )


def _with_products() -> tuple[FakeFirebase, dict]:
    from app.services.product_service import ProductService

    firebase = _seed()
    ProductService(firebase=firebase).seed_defaults()
    products = {p["name"]: p for p in ProductService(firebase=firebase).list_products()}
    return firebase, products


def test_product_rule_is_checked_first():
    firebase, products = _with_products()
    service = HackathonService(firebase=firebase)
    niat, academy = products["NIAT"]["id"], products["NxtWave Academy"]["id"]
    saved = service.set_visibility(
        "hack-1",
        HackathonVisibilityUpdateRequest(
            all_universities=True, all_batches=True, all_products=False, product_ids=[academy]
        ),
    )
    assert saved["all_products"] is False
    assert saved["product_ids"] == [academy]
    assert {item["name"] for item in saved["products"]} >= {"NIAT", "General"}

    hackathon = firebase.get_document("hackathons", "hack-1")
    assert visible_to_viewer(hackathon, _product_student(academy, "NON_NIAT")) is True
    assert (
        visible_to_viewer(hackathon, _product_student(niat, "NIAT", "uni-a", "batch-a1")) is False
    )
    assert visible_to_viewer(hackathon, None) is False


def test_campus_rule_applies_only_to_niat_students():
    firebase, products = _with_products()
    service = HackathonService(firebase=firebase)
    service.set_visibility(
        "hack-1",
        HackathonVisibilityUpdateRequest(
            all_universities=False,
            all_batches=False,
            university_ids=["uni-a"],
            batch_ids=["batch-a1"],
        ),
    )
    hackathon = firebase.get_document("hackathons", "hack-1")
    niat = products["NIAT"]["id"]
    assert student_can_see(hackathon, "uni-a", "batch-a1", niat, "NIAT") is True
    assert student_can_see(hackathon, "uni-b", "batch-b1", niat, "NIAT") is False
    assert student_can_see(hackathon, None, None, products["General"]["id"], "GENERAL") is True
    assert (
        student_can_see(hackathon, None, None, products["NxtWave Academy"]["id"], "NON_NIAT")
        is True
    )


def test_hackathon_saved_before_products_keeps_the_old_rule():
    # Stored without product fields: campus rule for every student, as before.
    hackathon = {
        "visibility": {
            "all_universities": False,
            "all_batches": True,
            "university_ids": ["uni-a"],
            "batch_ids": [],
        }
    }
    assert student_can_see(hackathon, "uni-a", None, "p-academy", "NON_NIAT") is True
    assert student_can_see(hackathon, None, None, "p-general", "GENERAL") is False
    assert student_can_see({"name": "No rule at all"}, None, None, "p-general", "GENERAL") is True


def test_product_ids_must_exist_and_select_all_clears_them():
    firebase, products = _with_products()
    service = HackathonService(firebase=firebase)
    with pytest.raises(ValueError, match="products do not exist"):
        service.set_visibility(
            "hack-1",
            HackathonVisibilityUpdateRequest(
                all_universities=True, all_batches=True, all_products=False, product_ids=["nope"]
            ),
        )
    with pytest.raises(ValueError, match="at least one product"):
        service.set_visibility(
            "hack-1",
            HackathonVisibilityUpdateRequest(
                all_universities=True, all_batches=True, all_products=False
            ),
        )
    saved = service.set_visibility(
        "hack-1",
        HackathonVisibilityUpdateRequest(
            all_universities=True,
            all_batches=True,
            all_products=True,
            product_ids=[products["NIAT"]["id"]],
        ),
    )
    assert saved["product_ids"] == []


def test_enrollment_uses_the_product_rule():
    firebase, products = _with_products()
    service = HackathonService(firebase=firebase)
    academy = products["NxtWave Academy"]["id"]
    service.set_visibility(
        "hack-1",
        HackathonVisibilityUpdateRequest(
            all_universities=True, all_batches=True, all_products=False, product_ids=[academy]
        ),
    )
    firebase.update_document(
        "hackathons",
        "hack-1",
        {
            "timeline": [
                {
                    "title": "Round 1",
                    "published": True,
                    "start_date": "2026-01-01",
                    "end_date": "2026-12-31",
                    "max_team_size": 1,
                }
            ]
        },
    )
    teams = TeamService(
        firebase=firebase,
        hackathon_service=service,
        user_service=type("Users", (), {"get_user": staticmethod(lambda _uid: {})})(),
    )
    with pytest.raises(ForbiddenError) as exc:
        teams.enroll_solo("hack-1", 0, _product_student(products["NIAT"]["id"], "NIAT"))
    assert exc.value.code == "NOT_VISIBLE"
    teams.enroll_solo("hack-1", 0, _product_student(academy, "NON_NIAT", uid="stu-academy"))
