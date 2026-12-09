"""Hackathon registration: products at create, eligibility, settings, register, admin list."""

import csv
import io

import pytest
from fastapi.testclient import TestClient

from app.exceptions import ForbiddenError, NotEligibleError, UnprocessableError
from app.middleware.auth_middleware import get_admin_user, get_current_user
from app.models.hackathon_model import HackathonCreateRequest, HackathonPrizes
from app.models.hackathon_registration_model import RegistrationSettingsUpdateRequest
from app.models.user_model import CurrentUser
from app.services.hackathon_registration_service import (
    REGISTRATIONS,
    HackathonRegistrationService,
)
from app.services.hackathon_service import HackathonService
from app.services.user_service import UserService
from app.utils.hackathon_registration import ineligible_reason
from app.utils.hackathon_visibility import student_can_see
from tests.signup_v2_fakes import FakeFirebase, seed_campuses, seed_products

STAMP = "2026-01-01T10:00:00+05:30"


def _world():
    firebase = FakeFirebase()
    products = seed_products(firebase)
    seed_campuses(firebase)
    # A second NIAT campus for "wrong campus".
    firebase.set_document(
        "universities",
        "uni-niat-2",
        {
            "name": "NIAT Pune",
            "location": "Pune",
            "college_type": "NIAT",
            "created_by": "admin-1",
            "created_at": STAMP,
            "updated_at": STAMP,
        },
    )
    firebase.set_document(
        "batches",
        "batch-3",
        {
            "university_id": "uni-niat-2",
            "name": "2025",
            "created_by": "admin-1",
            "created_at": STAMP,
            "updated_at": STAMP,
        },
    )
    firebase.set_document("themes", "theme-1", {"name": "AI", "description": "AI apps"})
    hackathons = HackathonService(firebase=firebase)
    service = HackathonRegistrationService(
        firebase=firebase,
        hackathon_service=hackathons,
        user_service=UserService(firebase=firebase),
    )
    return firebase, products, hackathons, service


def _student(firebase, uid, product, *, university_id=None, batch_id=None) -> CurrentUser:
    firebase.set_document(
        "users",
        uid,
        {
            "role": "student",
            "name": uid.title(),
            "email": f"{uid}@example.com",
            "product_id": product["id"],
            "product_name": product["name"],
            "product_category": product["category"],
            "university_id": university_id,
            "university": {"uni-niat": "NIAT Hyderabad", "uni-niat-2": "NIAT Pune"}.get(
                university_id or ""
            ),
            "batch_id": batch_id,
            "batch_name": {"batch-1": "2024", "batch-2": "2025", "batch-3": "2025"}.get(
                batch_id or ""
            ),
            "profile_completed": True,
        },
    )
    return CurrentUser(
        user_id=uid,
        email=f"{uid}@example.com",
        role="student",
        name=uid.title(),
        university_id=university_id,
        batch_id=batch_id,
        product_id=product["id"],
        product_category=product["category"],
    )


def _create(hackathons, **extra):
    request = HackathonCreateRequest(
        name="Build Week",
        description="Build something",
        start_date="2026-01-01",
        end_date="2026-12-31",
        guidelines="Be kind",
        evaluator_guidelines="Be fair",
        theme_ids=["theme-1"],
        prizes=HackathonPrizes(winner="A", first_runner_up="B", second_runner_up="C"),
        **extra,
    )
    return hackathons.create_hackathon(request, created_by="admin-1")


def _settings(**fields) -> RegistrationSettingsUpdateRequest:
    return RegistrationSettingsUpdateRequest(**{"registration_required": True, **fields})


# --- A. products at create ---


def test_create_stores_products_in_visibility_and_requires_registration():
    firebase, products, hackathons, _ = _world()
    created = _create(hackathons, all_products=False, product_ids=[products["NIAT"]["id"]])
    stored = firebase.get_document("hackathons", created["id"])
    assert stored["visibility"]["all_products"] is False
    assert stored["visibility"]["product_ids"] == [products["NIAT"]["id"]]
    assert stored["registration_required"] is True
    assert stored["eligible_university_ids"] == []
    assert stored["eligible_batch_ids"] == []
    assert "products" not in stored


def test_only_listed_products_see_the_hackathon():
    firebase, products, hackathons, _ = _world()
    created = _create(
        hackathons, all_products=False, product_ids=[products["NxtWave Academy"]["id"]]
    )
    hackathon = hackathons.get_hackathon(created["id"])
    academy = _student(firebase, "aca", products["NxtWave Academy"])
    general = _student(firebase, "gen", products["General"])
    assert student_can_see(hackathon, None, None, academy.product_id, academy.product_category)
    assert not student_can_see(hackathon, None, None, general.product_id, general.product_category)


def test_create_refuses_unknown_or_empty_products():
    _, _, hackathons, _ = _world()
    with pytest.raises(ValueError, match="do not exist"):
        _create(hackathons, all_products=False, product_ids=["nope"])
    with pytest.raises(ValueError, match="at least one product"):
        _create(hackathons, all_products=False, product_ids=[])


# --- B. eligibility ---


def _niat_hackathon(firebase, products, hackathons, service, **settings):
    created = _create(
        hackathons,
        all_products=False,
        product_ids=[products["NIAT"]["id"], products["NxtWave Academy"]["id"]],
    )
    service.save_settings(created["id"], _settings(**settings))
    return created["id"]


def test_niat_right_campus_and_batch_can_register():
    firebase, products, hackathons, service = _world()
    hid = _niat_hackathon(
        firebase,
        products,
        hackathons,
        service,
        eligible_university_ids=["uni-niat"],
        eligible_batch_ids=["batch-2"],
    )
    student = _student(
        firebase, "ok", products["NIAT"], university_id="uni-niat", batch_id="batch-2"
    )
    reg = service.register(hid, student)
    assert reg["id"] == f"{hid}_ok"
    assert reg["university"] == "NIAT Hyderabad"
    assert reg["batch_name"] == "2025"
    assert reg["product_name"] == "NIAT"
    assert reg["registered_at"]


@pytest.mark.parametrize(
    "university_id, batch_id, reason",
    [
        ("uni-niat-2", "batch-3", "CAMPUS_NOT_ELIGIBLE"),
        ("uni-niat", "batch-1", "BATCH_NOT_ELIGIBLE"),
    ],
)
def test_niat_wrong_campus_or_batch_is_not_eligible(university_id, batch_id, reason):
    firebase, products, hackathons, service = _world()
    hid = _niat_hackathon(
        firebase,
        products,
        hackathons,
        service,
        eligible_university_ids=["uni-niat"],
        eligible_batch_ids=["batch-2"],
    )
    student = _student(
        firebase, "no", products["NIAT"], university_id=university_id, batch_id=batch_id
    )
    with pytest.raises(NotEligibleError) as exc:
        service.register(hid, student)
    assert exc.value.reason == reason
    assert exc.value.client_detail()["code"] == "NOT_ELIGIBLE"
    assert firebase.get_document(REGISTRATIONS, f"{hid}_no") is None


@pytest.mark.parametrize("product_name", ["NxtWave Academy", "General"])
def test_academy_and_general_skip_campus_and_batch(product_name):
    firebase, products, hackathons, service = _world()
    created = _create(
        hackathons,
        all_products=False,
        product_ids=[products["NIAT"]["id"], products[product_name]["id"]],
    )
    service.save_settings(
        created["id"],
        _settings(eligible_university_ids=["uni-niat"], eligible_batch_ids=["batch-2"]),
    )
    student = _student(firebase, "free", products[product_name])
    assert service.register(created["id"], student)["user_id"] == "free"


def test_product_not_listed_is_not_eligible():
    firebase, products, hackathons, service = _world()
    hid = _niat_hackathon(firebase, products, hackathons, service)
    student = _student(firebase, "gen", products["General"])
    with pytest.raises(NotEligibleError) as exc:
        service.register(hid, student)
    assert exc.value.reason == "PRODUCT_NOT_ELIGIBLE"


def test_student_with_no_product_is_checked_like_niat():
    hackathon = {"eligible_university_ids": ["uni-niat"], "eligible_batch_ids": []}
    assert (
        ineligible_reason(
            hackathon, university_id="x", batch_id=None, product_id=None, product_category=None
        )
        == "CAMPUS_NOT_ELIGIBLE"
    )


def test_staff_cannot_register():
    _, _, hackathons, service = _world()
    created = _create(hackathons)
    admin = CurrentUser(user_id="a", email="a@x.com", role="admin", name="Admin")
    with pytest.raises(ForbiddenError) as exc:
        service.register(created["id"], admin)
    assert exc.value.code == "STUDENTS_ONLY"


# --- settings ---


def test_settings_get_returns_options_grouped_by_campus():
    _, products, hackathons, service = _world()
    created = _create(hackathons)
    payload = service.get_settings(created["id"])
    assert payload["registration_required"] is True
    assert payload["all_products"] is True
    assert {item["name"] for item in payload["products"]} == set(products)
    # NIAT campuses only, with their own batches.
    by_id = {uni["id"]: uni for uni in payload["universities"]}
    assert set(by_id) == {"uni-niat", "uni-niat-2"}
    assert {batch["id"] for batch in by_id["uni-niat"]["batches"]} == {"batch-1", "batch-2"}


@pytest.mark.parametrize(
    "fields, code",
    [
        (
            {"eligible_university_ids": ["uni-niat"], "eligible_batch_ids": ["batch-3"]},
            "BATCH_NOT_IN_CAMPUSES",
        ),
        ({"eligible_batch_ids": ["batch-x"]}, "BATCH_NOT_IN_CAMPUSES"),
        ({"eligible_batch_ids": ["nope"]}, "UNKNOWN_BATCH"),
        ({"eligible_university_ids": ["uni-other"]}, "CAMPUS_NOT_NIAT"),
        ({"all_products": False, "product_ids": []}, "INVALID_PRODUCTS"),
    ],
)
def test_bad_settings_are_422(fields, code):
    firebase, _, hackathons, service = _world()
    created = _create(hackathons)
    with pytest.raises(UnprocessableError) as exc:
        service.save_settings(created["id"], _settings(**fields))
    assert exc.value.status_code == 422
    assert exc.value.code == code
    assert firebase.get_document("hackathons", created["id"])["eligible_batch_ids"] == []


def test_settings_products_write_visibility_and_keep_the_campus_rule():
    firebase, products, hackathons, service = _world()
    created = _create(hackathons)
    firebase.update_document(
        "hackathons",
        created["id"],
        {
            "visibility": {
                **firebase.get_document("hackathons", created["id"])["visibility"],
                "all_universities": False,
                "university_ids": ["uni-niat"],
            }
        },
    )
    service.save_settings(
        created["id"],
        _settings(
            registration_required=False, all_products=False, product_ids=[products["General"]["id"]]
        ),
    )
    stored = firebase.get_document("hackathons", created["id"])
    assert stored["registration_required"] is False
    assert stored["visibility"]["product_ids"] == [products["General"]["id"]]
    assert stored["visibility"]["all_products"] is False
    assert stored["visibility"]["university_ids"] == ["uni-niat"]


# --- C. register ---


def test_register_twice_returns_the_same_registration():
    firebase, products, hackathons, service = _world()
    created = _create(hackathons)
    student = _student(firebase, "twice", products["General"])
    first = service.register(created["id"], student)
    # Even if the student would no longer be eligible, the registration stands.
    service.save_settings(
        created["id"], _settings(all_products=False, product_ids=[products["NIAT"]["id"]])
    )
    second = service.register(created["id"], student)
    assert first == second
    assert len(firebase.query_collection(REGISTRATIONS, "user_id", "==", "twice")) == 1


def test_student_statuses():
    firebase, products, hackathons, service = _world()
    open_one = _create(hackathons)
    narrow = _niat_hackathon(
        firebase, products, hackathons, service, eligible_university_ids=["uni-niat-2"]
    )
    student = _student(
        firebase, "s", products["NIAT"], university_id="uni-niat", batch_id="batch-1"
    )
    service.register(open_one["id"], student)
    statuses = service.statuses_for_student(
        student, [hackathons.get_hackathon(open_one["id"]), hackathons.get_hackathon(narrow)]
    )
    assert statuses[open_one["id"]] == {
        "is_registered": True,
        "is_eligible": True,
        "not_eligible_reason": None,
        "registration_full": False,
        "spots_left": None,
    }
    assert statuses[narrow] == {
        "is_registered": False,
        "is_eligible": False,
        "not_eligible_reason": "CAMPUS_NOT_ELIGIBLE",
        "registration_full": False,
        "spots_left": None,
    }


# --- E. admin list and export ---


def _three_registrations(firebase, products, hackathons, service):
    created = _create(hackathons)
    hid = created["id"]
    students = [
        _student(firebase, "ana", products["NIAT"], university_id="uni-niat", batch_id="batch-1"),
        _student(firebase, "ben", products["NIAT"], university_id="uni-niat", batch_id="batch-2"),
        _student(firebase, "cy", products["NIAT"], university_id="uni-niat-2", batch_id="batch-3"),
    ]
    for index, student in enumerate(students):
        service.register(hid, student)
        firebase.update_document(
            REGISTRATIONS,
            f"{hid}_{student.user_id}",
            {"registered_at": f"2026-02-0{index + 1}T10:00:00+05:30"},
        )
    return hid


def test_admin_list_is_newest_first_with_filters_and_pages():
    firebase, products, hackathons, service = _world()
    hid = _three_registrations(firebase, products, hackathons, service)

    everyone = service.list_registrations(hid)
    assert everyone["total"] == 3
    assert [row["user_id"] for row in everyone["items"]] == ["cy", "ben", "ana"]

    campus = service.list_registrations(hid, university_id="uni-niat")
    assert [row["user_id"] for row in campus["items"]] == ["ben", "ana"]
    batch = service.list_registrations(hid, university_id="uni-niat", batch_id="batch-1")
    assert [row["user_id"] for row in batch["items"]] == ["ana"]

    second_page = service.list_registrations(hid, page=2, page_size=2)
    assert second_page["total"] == 3
    assert [row["user_id"] for row in second_page["items"]] == ["ana"]


def test_export_csv_has_the_same_columns_and_filters():
    firebase, products, hackathons, service = _world()
    hid = _three_registrations(firebase, products, hackathons, service)
    content, filename = service.export_csv(hid, university_id="uni-niat")
    assert filename.startswith("registrations-build-week-")
    rows = list(csv.reader(io.StringIO(content.decode("utf-8-sig"))))
    assert rows[0] == ["Name", "Email", "Product", "Campus", "Batch", "Registered At"]
    assert rows[1][:5] == ["Ben", "ben@example.com", "NIAT", "NIAT Hyderabad", "2025"]
    assert len(rows) == 3


def test_purge_removes_registrations():
    firebase, products, hackathons, service = _world()
    created = _create(hackathons)
    service.register(created["id"], _student(firebase, "p", products["General"]))
    result = hackathons.purge_hackathon(created["id"], deleted_by="super")
    assert result["deleted_counts"]["registrations"] == 1
    assert firebase.query_collection(REGISTRATIONS, "hackathon_id", "==", created["id"]) == []


def test_draft_products_reach_the_published_hackathon():
    from app.models.hackathon_draft_model import HackathonDraftUpdateRequest
    from app.services.hackathon_draft_service import HackathonDraftService

    firebase, products, hackathons, _ = _world()
    drafts = HackathonDraftService(firebase=firebase, hackathon_service=hackathons)
    draft = drafts.create_draft(
        "admin-1",
        HackathonDraftUpdateRequest(
            name="Draft Week",
            description="d",
            start_date="2026-01-01",
            end_date="2026-12-31",
            guidelines="g",
            evaluator_guidelines="e",
            theme_ids=["theme-1"],
            prizes={"winner": "A", "first_runner_up": "B", "second_runner_up": "C"},
            timeline=[{"title": "R1", "start_date": "2026-01-01", "end_date": "2026-12-31"}],
            all_products=False,
            product_ids=[products["General"]["id"]],
        ),
    )
    assert draft["all_products"] is False
    published = drafts.publish_draft(draft["id"], "admin-1")
    stored = firebase.get_document("hackathons", published["id"])
    assert stored["visibility"]["product_ids"] == [products["General"]["id"]]
    assert stored["registration_required"] is True


def _drafts(firebase, hackathons, service):
    from app.services.hackathon_draft_service import HackathonDraftService

    return HackathonDraftService(
        firebase=firebase, hackathon_service=hackathons, registrations=service
    )


def _complete_draft(**fields):
    from app.models.hackathon_draft_model import HackathonDraftUpdateRequest

    return HackathonDraftUpdateRequest(
        name="Draft Week",
        description="d",
        start_date="2026-01-01",
        end_date="2026-12-31",
        guidelines="g",
        evaluator_guidelines="e",
        theme_ids=["theme-1"],
        prizes={"winner": "A", "first_runner_up": "B", "second_runner_up": "C"},
        timeline=[{"title": "R1", "start_date": "2026-01-01", "end_date": "2026-12-31"}],
        **fields,
    )


def test_draft_saves_reloads_and_publishes_registration_settings():
    from app.models.hackathon_draft_model import HackathonDraftUpdateRequest

    firebase, _, hackathons, service = _world()
    drafts = _drafts(firebase, hackathons, service)
    draft = drafts.create_draft("admin-1", _complete_draft())
    assert draft["registration_required"] is True
    assert draft["eligible_university_ids"] == []

    drafts.update_draft(
        draft["id"],
        HackathonDraftUpdateRequest(
            current_step="who_can_join",
            completed_steps=["basics", "who_can_join"],
            registration_required=False,
            eligible_university_ids=["uni-niat", "uni-niat"],
            eligible_batch_ids=["batch-2"],
        ),
    )
    reloaded = drafts.get_draft(draft["id"])
    assert reloaded["current_step"] == "who_can_join"
    assert reloaded["completed_steps"] == ["basics", "who_can_join"]
    assert reloaded["registration_required"] is False
    assert reloaded["eligible_university_ids"] == ["uni-niat"]
    assert reloaded["eligible_batch_ids"] == ["batch-2"]

    published = drafts.publish_draft(draft["id"], "admin-1")
    stored = firebase.get_document("hackathons", published["id"])
    assert stored["registration_required"] is False
    assert stored["eligible_university_ids"] == ["uni-niat"]
    assert stored["eligible_batch_ids"] == ["batch-2"]


@pytest.mark.parametrize(
    "fields, code",
    [
        (
            {"eligible_university_ids": ["uni-niat"], "eligible_batch_ids": ["batch-3"]},
            "BATCH_NOT_IN_CAMPUSES",
        ),
        ({"eligible_batch_ids": ["nope"]}, "UNKNOWN_BATCH"),
        ({"eligible_university_ids": ["uni-other"]}, "CAMPUS_NOT_NIAT"),
    ],
)
def test_draft_patch_rejects_bad_campuses(fields, code):
    from app.models.hackathon_draft_model import HackathonDraftUpdateRequest

    firebase, _, hackathons, service = _world()
    drafts = _drafts(firebase, hackathons, service)
    draft = drafts.create_draft("admin-1", _complete_draft())
    with pytest.raises(UnprocessableError) as exc:
        drafts.update_draft(draft["id"], HackathonDraftUpdateRequest(**fields))
    assert exc.value.code == code
    assert drafts.get_draft(draft["id"])["eligible_batch_ids"] == []


def test_draft_patch_checks_batches_against_saved_campuses():
    from app.models.hackathon_draft_model import HackathonDraftUpdateRequest

    firebase, _, hackathons, service = _world()
    drafts = _drafts(firebase, hackathons, service)
    draft = drafts.create_draft("admin-1", _complete_draft(eligible_university_ids=["uni-niat"]))
    with pytest.raises(UnprocessableError) as exc:
        drafts.update_draft(
            draft["id"], HackathonDraftUpdateRequest(eligible_batch_ids=["batch-3"])
        )
    assert exc.value.code == "BATCH_NOT_IN_CAMPUSES"


def test_old_draft_without_registration_fields_uses_defaults():
    firebase, _, hackathons, service = _world()
    drafts = _drafts(firebase, hackathons, service)
    draft = drafts.create_draft("admin-1", _complete_draft())
    stored = firebase.get_document("hackathon_drafts", draft["id"])
    for key in ("registration_required", "eligible_university_ids", "eligible_batch_ids"):
        stored.pop(key, None)
    firebase.set_document("hackathon_drafts", draft["id"], stored)

    reloaded = drafts.get_draft(draft["id"])
    assert reloaded["registration_required"] is True
    assert reloaded["eligible_university_ids"] == []
    assert reloaded["eligible_batch_ids"] == []
    published = drafts.publish_draft(draft["id"], "admin-1")
    assert firebase.get_document("hackathons", published["id"])["registration_required"] is True


def test_duplicate_draft_carries_registration_settings_and_edits_win():
    from app.models.hackathon_draft_model import HackathonDraftUpdateRequest

    firebase, _, hackathons, service = _world()
    source = _create(hackathons)
    service.save_settings(
        source["id"],
        _settings(eligible_university_ids=["uni-niat-2"], eligible_batch_ids=["batch-3"]),
    )
    drafts = _drafts(firebase, hackathons, service)
    draft = drafts.duplicate_hackathon(source["id"], "admin-1")
    assert draft["eligible_university_ids"] == ["uni-niat-2"]
    assert "who_can_join" in draft["completed_steps"]

    drafts.update_draft(
        draft["id"],
        HackathonDraftUpdateRequest(
            eligible_university_ids=["uni-niat"],
            eligible_batch_ids=[],
            timeline=[{"title": "R1", "start_date": "2026-01-01", "end_date": "2026-12-31"}],
        ),
    )
    published = drafts.publish_draft(draft["id"], "admin-1")
    stored = firebase.get_document("hackathons", published["id"])
    assert stored["eligible_university_ids"] == ["uni-niat"]
    assert stored["eligible_batch_ids"] == []


def test_publish_rechecks_campuses():
    firebase, _, hackathons, service = _world()
    drafts = _drafts(firebase, hackathons, service)
    draft = drafts.create_draft("admin-1", _complete_draft(eligible_batch_ids=["batch-3"]))
    firebase.delete_document("batches", "batch-3")
    with pytest.raises(UnprocessableError) as exc:
        drafts.publish_draft(draft["id"], "admin-1")
    assert exc.value.code == "UNKNOWN_BATCH"
    assert firebase.get_document("hackathon_drafts", draft["id"]) is not None


# --- routes ---


def _client(service, user):
    from app.dependencies import get_hackathon_registration_service
    from app.main import app

    app.dependency_overrides[get_hackathon_registration_service] = lambda: service
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_admin_user] = lambda: CurrentUser(
        user_id="admin-1", email="a@x.com", role="admin", name="Admin"
    )
    return app, TestClient(app)


def test_routes_register_settings_list_and_export():
    firebase, products, hackathons, service = _world()
    hid = _niat_hackathon(firebase, products, hackathons, service)
    student = _student(
        firebase, "web", products["NIAT"], university_id="uni-niat", batch_id="batch-1"
    )
    general = _student(firebase, "out", products["General"])
    app, client = _client(service, student)
    try:
        ok = client.post(f"/hackathons/{hid}/register")
        assert ok.status_code == 200, ok.text
        assert ok.json()["user_id"] == "web"
        again = client.post(f"/hackathons/{hid}/register")
        assert again.json() == ok.json()

        bad = client.put(
            f"/hackathons/{hid}/registration-settings",
            json={
                "registration_required": True,
                "eligible_university_ids": ["uni-niat"],
                "eligible_batch_ids": ["batch-3"],
            },
        )
        assert bad.status_code == 422
        assert bad.json()["detail"]["code"] == "BATCH_NOT_IN_CAMPUSES"

        settings = client.get(f"/hackathons/{hid}/registration-settings").json()
        assert settings["registration_required"] is True
        assert settings["all_products"] is False

        listed = client.get(f"/hackathons/{hid}/registrations?university_id=uni-niat").json()
        assert listed["total"] == 1
        export = client.get(f"/hackathons/{hid}/registrations/export")
        assert export.status_code == 200
        assert export.headers["content-type"].startswith("text/csv")

        app.dependency_overrides[get_current_user] = lambda: general
        refused = client.post(f"/hackathons/{hid}/register")
        assert refused.status_code == 403
        assert refused.json()["detail"] == {
            "code": "NOT_ELIGIBLE",
            "reason": "PRODUCT_NOT_ELIGIBLE",
            "message": "This hackathon is not open to your product.",
        }
    finally:
        app.dependency_overrides.clear()


def test_student_hackathon_list_and_detail_carry_registration_fields():
    from app.dependencies import get_hackathon_service

    firebase, products, hackathons, service = _world()
    open_one = _create(hackathons)["id"]
    firebase.set_document(
        "hackathons",
        "old",
        {
            **{
                k: v
                for k, v in firebase.get_document("hackathons", open_one).items()
                if k
                not in ("registration_required", "eligible_university_ids", "eligible_batch_ids")
            },
            "name": "Old one",
        },
    )
    student = _student(firebase, "s", products["General"])
    service.register(open_one, student)
    app, client = _client(service, student)
    app.dependency_overrides[get_hackathon_service] = lambda: hackathons
    try:
        listed = {item["id"]: item for item in client.get("/hackathons").json()}
        assert listed[open_one]["registration_required"] is True
        assert listed[open_one]["is_registered"] is True
        assert listed[open_one]["is_eligible"] is True
        assert listed["old"]["registration_required"] is False
        assert listed["old"]["is_registered"] is False

        detail = client.get(f"/hackathons/{open_one}").json()
        assert detail["is_registered"] is True
        assert detail["not_eligible_reason"] is None
    finally:
        app.dependency_overrides.clear()
