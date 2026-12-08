"""Student cancels a registration, admin removes one, list flags, activity labels."""

import pytest
from fastapi.testclient import TestClient

from app.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.middleware.auth_middleware import get_admin_user, get_current_user
from app.models.user_model import CurrentUser
from app.services.activity_log_service import describe_operation
from app.services.hackathon_registration_service import REGISTRATIONS
from tests.test_registration_gates import _setup, _user


def _in_use(call, message=None):
    with pytest.raises(ConflictError) as exc:
        call()
    assert exc.value.code == "REGISTRATION_IN_USE"
    if message:
        assert exc.value.detail == message


def _submission(firebase, sub_id, student_id, team_id=None):
    firebase.set_document(
        "submissions",
        sub_id,
        {
            "hackathon_id": "hack-1",
            "student_id": student_id,
            "hackathon_team_id": team_id,
            "round_index": 1 if team_id else 0,
        },
    )


def test_student_cancels_and_can_register_again():
    teams, registrations, _ = _setup(registration_required=True)
    registrations.register("hack-1", _user("solo"))

    registrations.cancel("hack-1", _user("solo"))
    assert registrations.firebase.get_document(REGISTRATIONS, "hack-1_solo") is None
    status = registrations.statuses_for_student(_user("solo"), [{"id": "hack-1"}])
    assert status["hack-1"]["is_registered"] is False

    registrations.register("hack-1", _user("solo"))
    assert teams.enroll_solo("hack-1", 0, _user("solo")).enrolled is True


def test_cancel_without_registration_is_404():
    _, registrations, _ = _setup(registration_required=True)
    with pytest.raises(NotFoundError) as exc:
        registrations.cancel("hack-1", _user("solo"))
    assert exc.value.code == "NOT_REGISTERED"


def test_staff_cannot_cancel():
    _, registrations, _ = _setup(registration_required=True)
    staff = CurrentUser(user_id="adm", email="a@x.com", role="admin", name="A")
    with pytest.raises(ForbiddenError) as exc:
        registrations.cancel("hack-1", staff)
    assert exc.value.code == "STUDENTS_ONLY"


def test_cancel_refused_after_enrollment_team_or_submission():
    teams, registrations, _ = _setup(registration_required=True)
    for uid in ("solo", "lead", "mate"):
        registrations.register("hack-1", _user(uid))
    teams.enroll_solo("hack-1", 0, _user("solo"))
    created = teams.create_team("hack-1", 1, _user("lead"), "Alpha")
    teams.join_team("hack-1", 1, _user("mate"), created.join_code.code)

    message = "You can't cancel after joining a team or submitting."
    for uid in ("solo", "lead", "mate"):
        _in_use(lambda: registrations.cancel("hack-1", _user(uid)), message)


def test_cancel_refused_with_a_submission_only():
    teams, registrations, _ = _setup(registration_required=True)
    registrations.register("hack-1", _user("solo"))
    _submission(registrations.firebase, "sub-1", "solo")
    _in_use(lambda: registrations.cancel("hack-1", _user("solo")))
    assert registrations.firebase.get_document(REGISTRATIONS, "hack-1_solo")


def test_admin_removes_registration():
    _, registrations, _ = _setup(registration_required=True)
    registrations.register("hack-1", _user("solo"))
    registrations.remove("hack-1", "solo")
    assert registrations.firebase.get_document(REGISTRATIONS, "hack-1_solo") is None
    with pytest.raises(NotFoundError) as exc:
        registrations.remove("hack-1", "solo")
    assert exc.value.code == "NOT_REGISTERED"


def test_admin_remove_refused_when_in_use():
    teams, registrations, _ = _setup(registration_required=True)
    registrations.register("hack-1", _user("lead"))
    teams.create_team("hack-1", 1, _user("lead"), "Alpha")
    _in_use(lambda: registrations.remove("hack-1", "lead"))


FLAGS = ("has_team", "has_enrollment", "has_submission", "can_remove")


def test_list_rows_carry_usage_flags_that_match_remove():
    teams, registrations, _ = _setup(registration_required=True)
    for uid in ("solo", "lead", "mate", "idle", "paper"):
        registrations.register("hack-1", _user(uid))
    teams.enroll_solo("hack-1", 0, _user("solo"))
    created = teams.create_team("hack-1", 1, _user("lead"), "Alpha")
    teams.join_team("hack-1", 1, _user("mate"), created.join_code.code)
    # The leader submits for the team; the member counts as submitted too.
    _submission(registrations.firebase, "sub-1", "lead", team_id=created.team.id)
    # A submission with no enrollment (older data) still blocks removal.
    _submission(registrations.firebase, "sub-2", "paper")

    rows = {row["user_id"]: row for row in registrations.list_registrations("hack-1")["items"]}
    flags = {uid: tuple(row[key] for key in FLAGS) for uid, row in rows.items()}
    assert flags == {
        "solo": (False, True, False, False),
        "lead": (True, True, True, False),
        "mate": (True, True, True, False),
        "idle": (False, False, False, True),
        "paper": (False, False, True, False),
    }

    # The remove endpoint gives the same answer for every row.
    for uid, row in rows.items():
        if row["can_remove"]:
            registrations.remove("hack-1", uid)
        else:
            _in_use(lambda: registrations.remove("hack-1", uid))
    left = {row["user_id"] for row in registrations.list_registrations("hack-1")["items"]}
    assert left == {"solo", "lead", "mate", "paper"}


def _client(service, user, *, admin=None):
    from app.dependencies import get_hackathon_registration_service
    from app.main import app

    app.dependency_overrides[get_hackathon_registration_service] = lambda: service
    app.dependency_overrides[get_current_user] = lambda: user
    if admin:
        app.dependency_overrides[get_admin_user] = lambda: admin
    return app, TestClient(app)


def test_routes_cancel_remove_and_list():
    teams, registrations, _ = _setup(registration_required=True)
    registrations.register("hack-1", _user("lead"))
    registrations.register("hack-1", _user("idle"))
    teams.create_team("hack-1", 1, _user("lead"), "Alpha")
    admin = CurrentUser(user_id="adm", email="a@x.com", role="admin", name="A")
    app, client = _client(registrations, _user("idle"), admin=admin)
    try:
        assert client.delete("/hackathons/hack-1/register").status_code == 204
        missing = client.delete("/hackathons/hack-1/register")
        assert missing.status_code == 404
        assert missing.json()["detail"]["code"] == "NOT_REGISTERED"

        listed = client.get("/hackathons/hack-1/registrations").json()
        assert [{key: row[key] for key in ("user_id", *FLAGS)} for row in listed["items"]] == [
            {
                "user_id": "lead",
                "has_team": True,
                "has_enrollment": True,
                "has_submission": False,
                "can_remove": False,
            }
        ]

        blocked = client.delete("/hackathons/hack-1/registrations/lead")
        assert blocked.status_code == 409
        assert blocked.json()["detail"]["code"] == "REGISTRATION_IN_USE"
    finally:
        app.dependency_overrides.clear()


def test_student_cannot_call_admin_remove():
    _, registrations, _ = _setup(registration_required=True)
    registrations.register("hack-1", _user("solo"))
    app, client = _client(registrations, _user("solo"))
    try:
        response = client.delete("/hackathons/hack-1/registrations/solo")
        assert response.status_code == 403
        assert registrations.firebase.get_document(REGISTRATIONS, "hack-1_solo")
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize(
    "method, path, label",
    [
        ("POST", "/hackathons/h1/register", "Registered for a hackathon"),
        ("DELETE", "/hackathons/h1/register", "Cancelled a registration"),
        ("DELETE", "/hackathons/h1/registrations/u1", "Removed a registration"),
        ("DELETE", "/hackathons/h1", "Deleted a hackathon"),
    ],
)
def test_activity_labels(method, path, label):
    assert describe_operation(method, path) == ("Hackathons", label)
