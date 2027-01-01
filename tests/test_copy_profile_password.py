"""One-time copy of the Firestore Profile Password hash to the auth service."""

import json
from unittest.mock import MagicMock

import pytest

from app.services.auth_service_client import AuthServiceClient
from app.utils import copy_profile_password

AUTH_URL = "http://auth.test"
PATH = f"{AUTH_URL}/internal/settings/profile-password"
SALT = "5f2b9c0d1e3a4b6c7d8e9f0a1b2c3d4e"
HASH = "9a8b7c6d5e4f30211203f4e5d6c7b8a99a8b7c6d5e4f30211203f4e5d6c7b8a9"


@pytest.fixture(autouse=True)
def _auth_env(monkeypatch):
    monkeypatch.setenv("AUTH_SERVICE_URL", AUTH_URL)
    monkeypatch.setenv("AUTH_SERVICE_INTERNAL_SECRET", "test-secret")
    monkeypatch.delenv("PROFILE_PASSWORD_PBKDF2_ITERATIONS", raising=False)


def _firebase(doc):
    firebase = MagicMock()
    firebase.get_document.return_value = doc
    return firebase


def _doc(is_default=False):
    return {
        "profile_password_salt": SALT,
        "profile_password_hash": HASH,
        "is_default_profile_password": is_default,
    }


def test_script_dry_run_never_prints_the_salt_or_hash(capsys):
    client = MagicMock()

    code = copy_profile_password.main([], firebase=_firebase(_doc()), client=client)

    out = capsys.readouterr().out
    assert code == 0
    assert "Profile Password found: yes" in out
    assert "Default password: no" in out
    assert "Iterations: 120000" in out
    assert "Dry run" in out
    assert SALT not in out and HASH not in out
    client.import_profile_password.assert_not_called()


def test_script_has_nothing_to_copy_for_the_default(capsys):
    client = MagicMock()

    code = copy_profile_password.main(
        ["--apply"], firebase=_firebase(_doc(is_default=True)), client=client
    )

    assert code == 0
    assert "nothing to copy" in capsys.readouterr().out
    client.import_profile_password.assert_not_called()


def test_script_without_a_password_has_nothing_to_copy(capsys):
    code = copy_profile_password.main([], firebase=_firebase(None), client=MagicMock())

    assert code == 0
    assert "Profile Password found: no" in capsys.readouterr().out


def test_script_apply_sends_the_stored_hash(capsys, monkeypatch):
    monkeypatch.setenv("PROFILE_PASSWORD_PBKDF2_ITERATIONS", "200000")
    client = MagicMock()
    client.import_profile_password.return_value = {"imported": True, "salt": SALT}

    code = copy_profile_password.main(["--apply"], firebase=_firebase(_doc()), client=client)

    out = capsys.readouterr().out
    assert code == 0
    client.import_profile_password.assert_called_once_with(
        {"salt": SALT, "hash": HASH, "iterations": 200000, "is_default": False}
    )
    assert "imported" in out
    assert SALT not in out and HASH not in out


def test_script_already_set_is_not_a_failure(capsys):
    session = MagicMock()
    session.request.return_value = MagicMock(status_code=409)
    session.request.return_value.json.return_value = {
        "detail": {"code": "PROFILE_PASSWORD_ALREADY_SET", "message": "Already changed"}
    }

    code = copy_profile_password.main(
        ["--apply"], firebase=_firebase(_doc()), client=AuthServiceClient(session=session)
    )

    captured = capsys.readouterr()
    assert code == 0
    assert (
        "The auth service already has a changed Profile Password, nothing copied." in captured.out
    )
    assert captured.err == ""
    assert SALT not in captured.out + captured.err and HASH not in captured.out + captured.err


def test_import_client_call():
    session = MagicMock()
    session.request.return_value = MagicMock(status_code=200)
    session.request.return_value.json.return_value = {"imported": True}

    AuthServiceClient(session=session).import_profile_password(
        {"salt": SALT, "hash": HASH, "iterations": 120000, "is_default": False}
    )

    call = session.request.call_args
    body = json.loads(call.kwargs["data"])
    assert (call.args[0], call.args[1], body["iterations"]) == ("POST", f"{PATH}/import", 120000)
