"""One-time copy of the released, unverified accounts to the auth service."""

import json
from unittest.mock import MagicMock

from app.services.auth_service_client import AuthServiceClient
from app.utils import copy_released_verification as copy_script


class FakeFirebase:
    def __init__(self, users) -> None:
        self.users = users
        self.writes: list[tuple] = []

    def query_collection(self, collection, field, operator, value):
        assert (collection, field, operator) == ("users", "verification_required", "==")
        return [user for user in self.users if user.get(field) == value]

    def set_document(self, *args):
        self.writes.append(("set", *args))

    def update_document(self, *args):
        self.writes.append(("update", *args))


USERS = [
    {"id": "1", "email": "Asha@Example.com", "verification_required": True},
    {
        "id": "2",
        "email": "ravi@example.com",
        "verification_required": True,
        "email_verified": False,
    },
    {"id": "3", "email": "done@example.com", "verification_required": True, "email_verified": True},
    {"id": "4", "email": "asha@example.com", "verification_required": True},
    {"id": "5", "email": "", "verification_required": True},
    {"id": "6", "email": "waiting@example.com", "verification_required": False},
]


def test_released_emails_keeps_only_unverified_released_accounts():
    assert copy_script.released_emails(USERS) == ["asha@example.com", "ravi@example.com"]


def test_copy_script_dry_run_prints_and_sends_nothing(capsys):
    client = MagicMock()
    firebase = FakeFirebase(USERS)

    assert copy_script.main([], firebase=firebase, client=client) == 0

    out = capsys.readouterr().out
    assert "Users to copy: 2" in out
    assert "asha@example.com" in out and "ravi@example.com" in out
    assert "Dry run" in out
    client.mark_verification_required.assert_not_called()
    assert firebase.writes == []


def test_copy_script_apply_sends_chunks_of_500_and_prints_the_result(capsys):
    users = [
        {"id": str(n), "email": f"user{n}@example.com", "verification_required": True}
        for n in range(1201)
    ]
    client = MagicMock()
    client.mark_verification_required.side_effect = [
        {"updated": 500, "not_found": 0},
        {"updated": 499, "not_found": ["user999@example.com"]},
        {"updated": 200, "not_found": 1},
    ]
    firebase = FakeFirebase(users)

    assert copy_script.main(["--apply"], firebase=firebase, client=client) == 0

    sizes = [len(call.args[0]) for call in client.mark_verification_required.call_args_list]
    assert sizes == [500, 500, 201]
    assert "Updated: 1199, not found: 2" in capsys.readouterr().out
    assert firebase.writes == []


def test_mark_verification_required_posts_the_emails(monkeypatch):
    monkeypatch.setenv("AUTH_SERVICE_URL", "http://auth.test")
    monkeypatch.setenv("AUTH_SERVICE_INTERNAL_SECRET", "test-secret")
    session = MagicMock()
    session.request.return_value = MagicMock(status_code=200)
    session.request.return_value.json.return_value = {"updated": 1, "not_found": 0}

    result = AuthServiceClient(session=session).mark_verification_required(["a@example.com"])

    assert result == {"updated": 1, "not_found": 0}
    call = session.request.call_args
    assert call.args == ("POST", "http://auth.test/internal/users/verification-required")
    assert json.loads(call.kwargs["data"]) == {"emails": ["a@example.com"]}
    assert call.kwargs["headers"]["X-Internal-Secret"] == "test-secret"


def test_copy_script_apply_needs_the_auth_service_settings(monkeypatch, capsys):
    monkeypatch.setenv("AUTH_SERVICE_URL", "")
    firebase = FakeFirebase([])

    assert copy_script.main(["--apply"], firebase=firebase) == 2
    assert "AUTH_SERVICE_URL" in capsys.readouterr().err
