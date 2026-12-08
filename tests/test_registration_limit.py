"""max_registrations: the cap, the counter, and what students and admins see."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import ValidationError

from app.exceptions import ConflictError, UnprocessableError
from app.models.hackathon_draft_model import HackathonDraftUpdateRequest
from app.models.hackathon_registration_model import RegistrationSettingsUpdateRequest
from app.services.hackathon_registration_service import COUNTS, REGISTRATIONS
from tests.test_hackathon_registration import (
    _client,
    _complete_draft,
    _create,
    _drafts,
    _settings,
    _student,
    _world,
)


def _students(firebase, products, count, prefix="s"):
    return [_student(firebase, f"{prefix}{i}", products["General"]) for i in range(count)]


def _full(call):
    with pytest.raises(ConflictError) as exc:
        call()
    assert exc.value.code == "REGISTRATIONS_FULL"


def test_register_up_to_the_limit_then_full():
    firebase, products, hackathons, service = _world()
    hid = _create(hackathons, max_registrations=3)["id"]
    first, second, third, late = _students(firebase, products, 4)
    for student in (first, second, third):
        service.register(hid, student)

    _full(lambda: service.register(hid, late))
    assert firebase.get_document(REGISTRATIONS, f"{hid}_{late.user_id}") is None
    assert service.registered_count(hid) == 3
    # Already registered still gets the registration back.
    assert service.register(hid, first)["user_id"] == first.user_id


def test_cancel_and_remove_free_a_spot():
    firebase, products, hackathons, service = _world()
    hid = _create(hackathons, max_registrations=2)["id"]
    first, second, third, fourth = _students(firebase, products, 4)
    service.register(hid, first)
    service.register(hid, second)
    _full(lambda: service.register(hid, third))

    service.cancel(hid, first)
    assert service.registered_count(hid) == 1
    service.register(hid, third)
    _full(lambda: service.register(hid, fourth))

    service.remove(hid, second.user_id)
    service.register(hid, fourth)
    assert service.registered_count(hid) == 2


def test_no_limit_by_default():
    firebase, products, hackathons, service = _world()
    created = _create(hackathons)
    assert firebase.get_document("hackathons", created["id"])["max_registrations"] is None
    for student in _students(firebase, products, 12):
        service.register(created["id"], student)
    assert service.registered_count(created["id"]) == 12


def test_settings_limit_below_current_count_is_422():
    firebase, products, hackathons, service = _world()
    hid = _create(hackathons)["id"]
    for student in _students(firebase, products, 3):
        service.register(hid, student)

    with pytest.raises(UnprocessableError) as exc:
        service.save_settings(hid, _settings(max_registrations=2))
    assert exc.value.code == "MAX_BELOW_CURRENT"
    assert "3 students are already registered" in exc.value.detail
    assert firebase.get_document("hackathons", hid)["max_registrations"] is None

    saved = service.save_settings(hid, _settings(max_registrations=3))
    assert (saved["max_registrations"], saved["registered_count"]) == (3, 3)
    # Left out keeps the limit; null removes it.
    assert service.save_settings(hid, _settings())["max_registrations"] == 3
    assert (
        service.save_settings(hid, _settings(max_registrations=None))["max_registrations"] is None
    )


@pytest.mark.parametrize("bad", [0, -1])
def test_limit_must_be_positive(bad):
    with pytest.raises(ValidationError):
        RegistrationSettingsUpdateRequest(registration_required=True, max_registrations=bad)
    with pytest.raises(ValidationError):
        HackathonDraftUpdateRequest(max_registrations=bad)


def test_counter_starts_from_existing_registrations():
    firebase, products, hackathons, service = _world()
    hid = _create(hackathons, max_registrations=2)["id"]
    # Registrations saved before the counter existed.
    for uid in ("old-1", "old-2"):
        firebase.set_document(REGISTRATIONS, f"{hid}_{uid}", {"hackathon_id": hid, "user_id": uid})
    assert firebase.get_document(COUNTS, hid) is None

    _full(lambda: service.register(hid, _students(firebase, products, 1)[0]))
    service.remove(hid, "old-1")
    assert firebase.get_document(COUNTS, hid)["count"] == 1


def test_many_students_at_once_never_pass_the_limit():
    firebase, products, hackathons, service = _world()
    hid = _create(hackathons, max_registrations=5)["id"]
    students = _students(firebase, products, 20)

    def attempt(student):
        try:
            service.register(hid, student)
            return "ok"
        except ConflictError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(attempt, students))

    assert results.count("ok") == 5
    assert results.count("REGISTRATIONS_FULL") == 15
    assert firebase.get_document(COUNTS, hid)["count"] == 5
    assert len(firebase.query_collection(REGISTRATIONS, "hackathon_id", "==", hid)) == 5


def test_student_sees_full_and_spots_left():
    firebase, products, hackathons, service = _world()
    limited = hackathons.get_hackathon(_create(hackathons, max_registrations=2)["id"])
    open_one = hackathons.get_hackathon(_create(hackathons)["id"])
    first, second = _students(firebase, products, 2)

    def status(hackathon):
        return {
            key: service.statuses_for_student(first, [hackathon])[hackathon["id"]][key]
            for key in ("registration_full", "spots_left")
        }

    assert status(limited) == {"registration_full": False, "spots_left": 2}
    service.register(limited["id"], first)
    assert status(limited) == {"registration_full": False, "spots_left": 1}
    service.register(limited["id"], second)
    assert status(limited) == {"registration_full": True, "spots_left": 0}
    assert status(open_one) == {"registration_full": False, "spots_left": None}

    cards = service.statuses_for_hackathon_ids(first, [limited["id"], open_one["id"]])
    assert cards[limited["id"]]["spots_left"] == 0


def test_settings_and_list_show_count_and_limit():
    firebase, products, hackathons, service = _world()
    hid = _create(hackathons, max_registrations=4)["id"]
    for student in _students(firebase, products, 3):
        service.register(hid, student)

    settings = service.get_settings(hid)
    assert (settings["registered_count"], settings["max_registrations"]) == (3, 4)
    page = service.list_registrations(hid, page_size=1)
    assert (page["registered_count"], page["max_registrations"], page["total"]) == (3, 4, 3)


def test_draft_saves_publishes_and_duplicates_the_limit():
    firebase, _, hackathons, service = _world()
    drafts = _drafts(firebase, hackathons, service)
    draft = drafts.create_draft("admin-1", _complete_draft(max_registrations=50))
    assert draft["max_registrations"] == 50

    # Other fields leave it alone; an explicit null removes it.
    drafts.update_draft(draft["id"], HackathonDraftUpdateRequest(current_step="who_can_join"))
    assert drafts.get_draft(draft["id"])["max_registrations"] == 50
    drafts.update_draft(draft["id"], HackathonDraftUpdateRequest(max_registrations=None))
    assert drafts.get_draft(draft["id"])["max_registrations"] is None
    drafts.update_draft(draft["id"], HackathonDraftUpdateRequest(max_registrations=40))

    published = drafts.publish_draft(draft["id"], "admin-1")
    assert firebase.get_document("hackathons", published["id"])["max_registrations"] == 40
    assert drafts.duplicate_hackathon(published["id"], "admin-1")["max_registrations"] == 40


def test_old_draft_has_no_limit():
    firebase, _, hackathons, service = _world()
    drafts = _drafts(firebase, hackathons, service)
    draft = drafts.create_draft("admin-1", _complete_draft())
    stored = firebase.get_document("hackathon_drafts", draft["id"])
    stored.pop("max_registrations", None)
    firebase.set_document("hackathon_drafts", draft["id"], stored)
    assert drafts.get_draft(draft["id"])["max_registrations"] is None
    published = drafts.publish_draft(draft["id"], "admin-1")
    assert firebase.get_document("hackathons", published["id"])["max_registrations"] is None


def test_routes_full_and_max_below_current():
    firebase, products, hackathons, service = _world()
    hid = _create(hackathons)["id"]
    first, second, late = _students(firebase, products, 3)
    service.register(hid, first)
    service.register(hid, second)
    app, client = _client(service, late)
    url = f"/hackathons/{hid}/registration-settings"
    try:
        below = client.put(url, json={"registration_required": True, "max_registrations": 1})
        assert below.status_code == 422
        assert below.json()["detail"]["code"] == "MAX_BELOW_CURRENT"
        zero = client.put(url, json={"registration_required": True, "max_registrations": 0})
        assert zero.status_code == 422

        saved = client.put(url, json={"registration_required": True, "max_registrations": 2})
        assert saved.status_code == 200, saved.text
        assert (saved.json()["registered_count"], saved.json()["max_registrations"]) == (2, 2)

        full = client.post(f"/hackathons/{hid}/register")
        assert full.status_code == 409
        assert full.json()["detail"]["code"] == "REGISTRATIONS_FULL"

        listed = client.get(f"/hackathons/{hid}/registrations").json()
        assert (listed["registered_count"], listed["max_registrations"]) == (2, 2)
    finally:
        app.dependency_overrides.clear()
