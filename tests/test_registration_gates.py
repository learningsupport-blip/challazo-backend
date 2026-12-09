"""Teams, enrollment and submissions wait for registration when a hackathon requires it."""

from datetime import datetime

import pytest

from app.exceptions import ForbiddenError
from app.models.user_model import CurrentUser
from app.services.hackathon_registration_service import HackathonRegistrationService
from app.services.hackathon_service import HackathonService
from app.services.submission.base import SubmissionServiceBase
from app.services.team_service import TeamService
from app.services.user_service import UserService
from app.utils.time import IST
from tests.signup_v2_fakes import FakeFirebase

NOW = datetime(2026, 8, 19, 12, 0, tzinfo=IST)


def _round(title, **fields):
    return {
        "title": title,
        "published": True,
        "start_date": "2026-01-01",
        "end_date": "2026-12-31",
        **fields,
    }


def _setup(**hackathon_fields):
    firebase = FakeFirebase()
    firebase.set_document(
        "hackathons",
        "hack-1",
        {
            "name": "Gated",
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
            "timeline": [
                _round("Solo", max_team_size=1),
                _round("Team", team_size_mode="multi", min_team_size=1, max_team_size=3),
            ],
            **hackathon_fields,
        },
    )
    for uid in ("solo", "lead", "mate"):
        firebase.set_document(
            "users",
            uid,
            {"role": "student", "name": uid.title(), "email": f"{uid}@example.com"},
        )
    hackathons = HackathonService(firebase=firebase)
    users = UserService(firebase=firebase)
    registrations = HackathonRegistrationService(
        firebase=firebase, hackathon_service=hackathons, user_service=users
    )
    teams = TeamService(
        firebase=firebase,
        hackathon_service=hackathons,
        user_service=users,
        now_fn=lambda: NOW,
        registrations=registrations,
    )
    submissions = SubmissionServiceBase(
        firebase=firebase,
        user_service=users,
        hackathon_service=hackathons,
        team_service=teams,
    )
    return teams, registrations, submissions


def _user(uid):
    return CurrentUser(user_id=uid, email=f"{uid}@example.com", role="student", name=uid)


def _blocked(call):
    with pytest.raises(ForbiddenError) as exc:
        call()
    assert exc.value.code == "REGISTRATION_REQUIRED"


def test_unregistered_student_is_blocked_everywhere():
    teams, _, submissions = _setup(registration_required=True)
    _blocked(lambda: teams.enroll_solo("hack-1", 0, _user("solo")))
    _blocked(lambda: teams.create_team("hack-1", 1, _user("lead"), "Alpha"))
    _blocked(lambda: teams.join_team("hack-1", 1, _user("mate"), "123456"))
    _blocked(lambda: submissions._resolve_submission_team("hack-1", 0, "solo"))


def test_after_registering_everything_works():
    teams, registrations, submissions = _setup(registration_required=True)
    for uid in ("solo", "lead", "mate"):
        registrations.register("hack-1", _user(uid))

    assert teams.enroll_solo("hack-1", 0, _user("solo")).enrolled is True
    created = teams.create_team("hack-1", 1, _user("lead"), "Alpha")
    joined = teams.join_team("hack-1", 1, _user("mate"), created.join_code.code)
    assert joined.team.member_count == 2
    assert submissions._resolve_submission_team("hack-1", 0, "solo") == ("Solo (Solo)", None)
    assert submissions._resolve_submission_team("hack-1", 1, "lead")[0] == "Alpha"


def test_participation_screen_still_loads_before_registering():
    teams, _, _ = _setup(registration_required=True)
    result = teams.get_participation("hack-1", 0, _user("solo"))
    assert result.enrolled is False


@pytest.mark.parametrize("fields", [{}, {"registration_required": False}])
def test_old_or_optional_hackathon_behaves_as_before(fields):
    teams, _, submissions = _setup(**fields)
    assert teams.enroll_solo("hack-1", 0, _user("solo")).enrolled is True
    created = teams.create_team("hack-1", 1, _user("lead"), "Alpha")
    teams.join_team("hack-1", 1, _user("mate"), created.join_code.code)
    assert submissions._resolve_submission_team("hack-1", 0, "solo") == ("Solo (Solo)", None)
