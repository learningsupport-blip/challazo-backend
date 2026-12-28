"""Firebase -> challazo-auth-service user migration, with the auth service mocked."""

from __future__ import annotations

import csv
import json
from unittest.mock import MagicMock, patch

import pytest
import requests

from app.exceptions import InfrastructureError
from app.services.auth_service_client import AuthServiceClient
from app.utils import auth_service_user_migration as migration
from app.utils.auth_service_user_migration import (
    IMPORT,
    IMPORT_WITHOUT_PROFILE,
    SKIP,
    MigrationError,
    apply_plan,
    build_plan,
    format_summary,
    load_auth_export,
    write_report,
)
from scripts import migrate_users_to_auth_service as script
from tests.signup_v2_fakes import FakeFirebase

HASH = "c2VjcmV0LWZpcmViYXNlLWhhc2g="
SALT = "c2FsdHktc2FsdA=="


@pytest.fixture(autouse=True)
def _auth_env(monkeypatch):
    monkeypatch.setenv("AUTH_SERVICE_URL", "http://auth.test")
    monkeypatch.setenv("AUTH_SERVICE_INTERNAL_SECRET", "test-secret")


def _login(uid, email, **extra):
    account = {
        "localId": uid,
        "email": email,
        "passwordHash": HASH,
        "salt": SALT,
        "createdAt": "1735689600000",
    }
    account.update(extra)
    return account


def _profile(uid, **extra):
    profile = {
        "id": uid,
        "email": f"{uid}@example.com",
        "first_name": "Asha",
        "last_name": "Rao",
        "name": "Asha Rao",
        "role": "student",
        "product_id": "p1",
        "university_id": "u1",
        "batch_id": "b1",
        "niat_id": "N123",
        "mobile_no": "+919876543210",
        "profile_completed": True,
        "approval_status": "approved",
        "created_at": "2026-01-02T10:00:00+05:30",
    }
    profile.update(extra)
    return profile


def _by_uid(plan):
    return {user["legacy_uid"]: user for user in plan.users}


def _row(plan, uid):
    return next(row for row in plan.rows if row.legacy_uid == uid)


# ----- plan ------------------------------------------------------------------


def test_login_with_profile_maps_every_field():
    plan = build_plan([_login("uid-1", "Uid-1@Example.com")], [_profile("uid-1")])

    assert _by_uid(plan)["uid-1"] == {
        "legacy_uid": "uid-1",
        "email": "uid-1@example.com",
        "first_name": "Asha",
        "last_name": "Rao",
        "role": "student",
        "custom_role_id": None,
        "product_id": "p1",
        "university_id": "u1",
        "batch_id": "b1",
        "niat_id": "N123",
        "mobile_number": "9876543210",
        "profile_completed": True,
        "approval_status": "approved",
        "is_active": True,
        "created_at": "2026-01-02T10:00:00+05:30",
        "firebase_password_hash": HASH,
        "firebase_salt": SALT,
    }
    row = _row(plan, "uid-1")
    assert (row.action, row.has_password, row.problems) == (IMPORT, True, [])


def test_staff_disabled_and_incomplete_profile():
    plan = build_plan(
        [_login("eval-1", "e@x.com", disabled=True)],
        [
            _profile(
                "eval-1",
                email="e@x.com",
                role="evaluator",
                approval_status="pending",
                profile_completed=False,
                created_at=None,
            )
        ],
    )
    user = _by_uid(plan)["eval-1"]
    assert user["role"] == "evaluator"
    assert user["approval_status"] == "pending"
    assert user["profile_completed"] is False
    assert user["is_active"] is False
    # No Firestore created_at: the Firebase account's creation time.
    assert user["created_at"] == "2025-01-01T00:00:00+00:00"


def test_staff_send_employee_id_phone_verified_and_profile_completed():
    plan = build_plan(
        [_login("admin-1", "a@x.com"), _login("uid-1", "uid-1@example.com")],
        [
            _profile(
                "admin-1",
                email="a@x.com",
                role="admin",
                approval_status=None,
                employee_id=" NW0001 ",
                phone_verified=True,
                profile_completed=True,
            ),
            _profile("uid-1"),
        ],
    )
    sent = _by_uid(plan)
    assert sent["admin-1"]["employee_id"] == "NW0001"
    assert sent["admin-1"]["phone_verified"] is True
    assert sent["admin-1"]["profile_completed"] is True
    assert sent["admin-1"]["mobile_number"] == "9876543210"
    # Students do their own profile in the auth service: no staff fields.
    assert "employee_id" not in sent["uid-1"]
    assert "phone_verified" not in sent["uid-1"]


def test_custom_staff_role_is_sent_with_its_role_id():
    plan = build_plan(
        [_login("staff-1", "t@x.com"), _login("staff-2", "u@x.com")],
        [
            _profile("staff-1", email="t@x.com", role="custom", custom_role_id="theme-editor"),
            _profile("staff-2", email="u@x.com", role="custom"),
        ],
    )
    sent = _by_uid(plan)
    assert sent["staff-1"]["role"] == "custom"
    assert sent["staff-1"]["custom_role_id"] == "theme-editor"
    # The auth service would skip it too; say so in the dry run.
    assert "staff-2" not in sent
    assert _row(plan, "staff-2").problems == ["role custom without custom_role_id"]


def test_login_without_profile_sends_only_login_fields():
    plan = build_plan([_login("uid-2", "b@x.com", displayName="Ravi Kumar Teja")], [])
    assert _by_uid(plan)["uid-2"] == {
        "legacy_uid": "uid-2",
        "email": "b@x.com",
        "first_name": "Ravi",
        "last_name": "Kumar Teja",
        "firebase_password_hash": HASH,
        "firebase_salt": SALT,
    }
    assert _row(plan, "uid-2").action == IMPORT_WITHOUT_PROFILE

    no_name = build_plan([_login("uid-3", "c@x.com")], [])
    assert set(_by_uid(no_name)["uid-3"]) == {
        "legacy_uid",
        "email",
        "firebase_password_hash",
        "firebase_salt",
    }


def test_profile_without_login_is_reported_not_sent():
    plan = build_plan([], [_profile("orphan")])
    assert plan.users == []
    row = _row(plan, "orphan")
    assert row.action == SKIP
    assert row.problems == ["no Firebase login"]
    assert row.email == "orphan@example.com"


def test_problems_are_reported():
    plan = build_plan(
        [
            _login("no-email", ""),
            _login("dup-1", "same@x.com"),
            _login("dup-2", "SAME@x.com"),
            _login("bad-role", "r@x.com"),
            _login("half-hash", "h@x.com", salt=""),
            _login("phone-only", "p@x.com", passwordHash=None, salt=None),
            _login("moved", "new@x.com"),
            {"email": "nobody@x.com"},
        ],
        [
            _profile("bad-role", email="r@x.com", role="owner"),
            _profile("moved", email="old@x.com", approval_status="rejected"),
        ],
    )
    sent = _by_uid(plan)

    assert "no email" in _row(plan, "no-email").problems
    for uid in ("dup-1", "dup-2"):
        assert _row(plan, uid).problems == ["duplicate email"]
        assert uid not in sent
    assert _row(plan, "bad-role").problems == ["unknown role 'owner'"]
    assert "bad-role" not in sent

    # Still imported, just without a password.
    assert "firebase_password_hash" not in sent["half-hash"]
    assert _row(plan, "half-hash").problems == [
        "password hash without salt; imported without a password"
    ]
    assert "firebase_password_hash" not in sent["phone-only"]
    assert _row(plan, "phone-only").problems == []

    assert sent["moved"]["email"] == "new@x.com"
    assert sent["moved"]["approval_status"] is None
    assert len(_row(plan, "moved").problems) == 2
    assert _row(plan, "").problems == ["no localId"]


def test_load_auth_export(tmp_path):
    path = tmp_path / "users.json"
    path.write_text(json.dumps({"users": [_login("uid-1", "a@x.com")]}), encoding="utf-8")
    assert load_auth_export(path)[0]["localId"] == "uid-1"

    path.write_text("[]", encoding="utf-8")
    with pytest.raises(MigrationError):
        load_auth_export(path)
    with pytest.raises(MigrationError):
        load_auth_export(tmp_path / "missing.json")


# ----- report never holds hashes -----------------------------------------------


def test_report_and_summary_have_no_hashes(tmp_path):
    plan = build_plan(
        [_login("uid-1", "a@x.com"), _login("uid-2", "b@x.com")],
        [_profile("uid-1"), _profile("orphan")],
    )
    report = tmp_path / "report.csv"
    write_report(plan, report)

    text = report.read_text(encoding="utf-8")
    summary = format_summary(plan)
    for secret in (HASH, SALT):
        assert secret not in text
        assert secret not in summary

    rows = list(csv.DictReader(report.open(encoding="utf-8")))
    assert list(rows[0]) == list(migration.REPORT_COLUMNS)
    assert {row["legacy_uid"]: row["action"] for row in rows} == {
        "uid-1": IMPORT,
        "uid-2": IMPORT_WITHOUT_PROFILE,
        "orphan": SKIP,
    }
    assert "To import:                2" in summary


# ----- apply -------------------------------------------------------------------


class RecordingClient(AuthServiceClient):
    def __init__(self, fail_on_batch=None, fail_catalog=False, fail_roles=False):
        super().__init__(session=MagicMock())
        self.calls: list[tuple[str, int]] = []
        self.fail_on_batch = fail_on_batch
        self.fail_catalog = fail_catalog
        self.fail_roles = fail_roles

    def sync_catalog(self, catalog):
        self.calls.append(("catalog", len(catalog["products"])))
        if self.fail_catalog:
            raise InfrastructureError("Catalog sync failed with 500")
        return {}

    def sync_roles(self, roles):
        self.calls.append(("roles", len(roles)))
        if self.fail_roles:
            raise InfrastructureError("Role sync failed with 500")
        return {}

    def import_users(self, users):
        self.calls.append(("import", len(users)))
        if self.fail_on_batch == sum(1 for call in self.calls if call[0] == "import"):
            raise InfrastructureError("User import failed with 500")
        return _import_response(total=len(users), created=len(users))


def _import_response(total=0, created=0, updated=0, matched_existing=0, skipped=0, problems=()):
    """Shaped like the auth service's UserImportResponse."""
    return {
        "total": total,
        "created": created,
        "updated": updated,
        "matched_existing": matched_existing,
        "skipped": skipped,
        "problems": list(problems),
    }


def _big_plan(count):
    return build_plan([_login(f"uid-{i}", f"u{i}@x.com") for i in range(count)], [])


CATALOG = {"products": [{"id": "p1"}], "universities": [], "batches": []}
ROLES = [{"id": "campus-team", "name": "Campus Team", "permissions": ["overview"]}]


def test_apply_syncs_catalog_then_sends_batches_of_500():
    client = RecordingClient()
    results = apply_plan(_big_plan(1001), client, CATALOG, ROLES)
    assert client.calls == [
        ("catalog", 1),
        ("roles", 1),
        ("import", 500),
        ("import", 500),
        ("import", 1),
    ]
    assert [result["created"] for result in results] == [500, 500, 1]


def test_import_results_sum_counts_and_list_problems():
    text = migration.format_import_results(
        [
            _import_response(
                total=500,
                created=497,
                updated=1,
                matched_existing=1,
                skipped=1,
                problems=[
                    {
                        "legacy_uid": "uid-7",
                        "email": "admin@x.com",
                        "result": "matched_existing",
                        "reason": "matched an existing user of this service; set legacy_uid",
                    },
                    {
                        "legacy_uid": "uid-9",
                        "email": "t@x.com",
                        "result": "skipped",
                        "reason": "unknown role: theme-editor",
                    },
                ],
            ),
            _import_response(
                total=3,
                created=2,
                skipped=1,
                problems=[
                    {
                        "legacy_uid": "uid-12",
                        "email": None,
                        "result": "skipped",
                        "reason": "email is required",
                    },
                ],
            ),
        ]
    )
    assert text.splitlines() == [
        "total:            503",
        "created:          499",
        "updated:          1",
        "matched_existing: 1",
        "skipped:          2",
        "problems:         3",
        "  matched_existing uid-7 admin@x.com: "
        "matched an existing user of this service; set legacy_uid",
        "  skipped uid-9 t@x.com: unknown role: theme-editor",
        "  skipped uid-12 -: email is required",
    ]


def test_apply_stops_at_a_failed_batch():
    client = RecordingClient(fail_on_batch=2)
    with pytest.raises(MigrationError) as exc:
        apply_plan(_big_plan(1200), client, CATALOG, ROLES)
    assert "Batch 2 (users 501-1000)" in str(exc.value)
    assert client.calls == [("catalog", 1), ("roles", 1), ("import", 500), ("import", 500)]


def test_failed_catalog_sync_sends_no_users():
    client = RecordingClient(fail_catalog=True)
    with pytest.raises(MigrationError):
        apply_plan(_big_plan(3), client, CATALOG, ROLES)
    assert client.calls == [("catalog", 1)]


def test_failed_role_sync_sends_no_users():
    client = RecordingClient(fail_roles=True)
    with pytest.raises(MigrationError) as exc:
        apply_plan(_big_plan(3), client, CATALOG, ROLES)
    assert "Role sync failed" in str(exc.value)
    assert client.calls == [("catalog", 1), ("roles", 1)]


def test_import_users_client_call():
    session = MagicMock()
    answer = _import_response(total=1, created=1)
    session.request.return_value = MagicMock(status_code=200, json=lambda: answer)
    client = AuthServiceClient(session=session)

    assert client.import_users([{"legacy_uid": "uid-1"}]) == answer
    call = session.request.call_args
    assert call.args == ("POST", "http://auth.test/internal/users/import")
    assert call.kwargs["headers"]["X-Internal-Secret"] == "test-secret"
    assert json.loads(call.kwargs["data"]) == {"users": [{"legacy_uid": "uid-1"}]}

    with pytest.raises(ValueError):
        client.import_users([{}] * 501)

    session.request.return_value = MagicMock(status_code=400)
    session.request.return_value.json.return_value = {"detail": {"code": "INVALID_IMPORT"}}
    with pytest.raises(InfrastructureError) as exc:
        client.import_users([{"legacy_uid": "uid-1", "firebase_password_hash": HASH}])
    assert HASH not in exc.value.detail
    assert "INVALID_IMPORT" in exc.value.detail

    session.request.side_effect = requests.ConnectionError("down")
    with pytest.raises(InfrastructureError):
        client.import_users([{"legacy_uid": "uid-1"}])


# ----- script ------------------------------------------------------------------


def _firebase_with_profiles(*profiles):
    firebase = FakeFirebase()
    for profile in profiles:
        firebase.set_document("users", profile["id"], profile)
    return firebase


def test_script_dry_run_prints_summary_and_sends_nothing(tmp_path, capsys):
    export = tmp_path / "users.json"
    export.write_text(
        json.dumps({"users": [_login("uid-1", "uid-1@example.com"), _login("uid-2", "b@x.com")]}),
        encoding="utf-8",
    )
    report = tmp_path / "report.csv"
    firebase = _firebase_with_profiles(_profile("uid-1"))

    with (
        patch("app.services.firebase.FirebaseService", return_value=firebase),
        patch.object(script, "apply_plan") as apply,
    ):
        assert script.main([str(export), "--report", str(report)]) == 0

    apply.assert_not_called()
    out = capsys.readouterr().out
    assert "Dry run" in out
    assert "To import:                2" in out
    for secret in (HASH, SALT):
        assert secret not in out
        assert secret not in report.read_text(encoding="utf-8")


def test_script_apply_needs_auth_service_settings(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AUTH_SERVICE_URL", "")
    export = tmp_path / "users.json"
    export.write_text(json.dumps({"users": []}), encoding="utf-8")
    assert script.main([str(export), "--apply"]) == 2
    assert "AUTH_SERVICE_URL" in capsys.readouterr().err


def test_script_apply_sends_catalog_and_users(tmp_path, capsys):
    export = tmp_path / "users.json"
    export.write_text(json.dumps({"users": [_login("uid-1", "a@x.com")]}), encoding="utf-8")
    firebase = _firebase_with_profiles()
    client = RecordingClient()

    with (
        patch("app.services.firebase.FirebaseService", return_value=firebase),
        patch("app.services.auth_service_client.AuthServiceClient", return_value=client),
    ):
        code = script.main([str(export), "--apply", "--report", str(tmp_path / "r.csv")])

    assert code == 0
    assert client.calls[0][0] == "catalog"
    assert client.calls[1] == ("roles", 0)
    assert client.calls[2] == ("import", 1)
    out = capsys.readouterr().out
    assert "Sent 1 users in 1 batches. The auth service reports:" in out
    assert "created:          1" in out
    assert "problems:         0" in out
    assert HASH not in out
