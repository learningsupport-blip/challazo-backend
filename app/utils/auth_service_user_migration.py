"""
Move Challazo's users to challazo-auth-service.

Reads a Firebase Auth export (``firebase auth:export users.json --format=JSON``)
and the Firestore ``users`` collection, joins them by uid (Firebase
``localId`` = Firestore document id) and builds the users for
``POST /internal/users/import``. Run it with
scripts/migrate_users_to_auth_service.py.

- A login with a Firestore profile is sent with its profile fields.
- A login without a profile is sent with only ``legacy_uid``, ``email``, the
  name if Firebase has one, and the password hash; the auth service imports
  it as a student with ``profile_completed = false``.
- A profile without a login is listed in the report and not sent.

Password hashes and salts only ever go into the import request. They are
never in the summary, the CSV report or a log line.
"""

from __future__ import annotations

import csv
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from app.exceptions import InfrastructureError
from app.services.auth_service_client import USER_IMPORT_BATCH_SIZE, AuthServiceClient
from app.utils.phone import ten_digit_mobile


ROLES = frozenset({"super_admin", "admin", "custom", "evaluator", "student"})
APPROVAL_STATUSES = frozenset({"pending", "approved"})

IMPORT = "import"
IMPORT_WITHOUT_PROFILE = "import_without_profile"
SKIP = "skip"

REPORT_COLUMNS = ("legacy_uid", "email", "role", "action", "has_password", "problems")


class MigrationError(Exception):
    pass


@dataclass
class ReportRow:
    legacy_uid: str
    email: str = ""
    role: str = ""
    action: str = SKIP
    has_password: bool = False
    problems: list[str] = field(default_factory=list)


@dataclass
class MigrationPlan:
    logins: int = 0
    profiles: int = 0
    # Import bodies. These hold password hashes: never print or write them.
    users: list[dict[str, Any]] = field(default_factory=list)
    rows: list[ReportRow] = field(default_factory=list)

    def count(self, action: str) -> int:
        return sum(1 for row in self.rows if row.action == action)


def load_auth_export(path: str | Path) -> list[dict[str, Any]]:
    """The ``users`` list of a ``firebase auth:export --format=JSON`` file."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MigrationError(f"Could not read the Firebase export {path}: {exc}") from exc
    users = data.get("users") if isinstance(data, dict) else None
    if not isinstance(users, list):
        raise MigrationError(f"{path} is not a Firebase auth export (no users list)")
    return users


def build_plan(
    auth_users: list[dict[str, Any]], profiles: Iterable[dict[str, Any]]
) -> MigrationPlan:
    by_id = {str(p["id"]): p for p in profiles if p.get("id")}
    plan = MigrationPlan(logins=len(auth_users), profiles=len(by_id))

    candidates: list[tuple[ReportRow, dict[str, Any] | None]] = []
    seen: set[str] = set()
    for account in auth_users:
        uid = str(account.get("localId") or "").strip()
        if not uid:
            candidates.append((ReportRow(legacy_uid="", problems=["no localId"]), None))
            continue
        seen.add(uid)
        profile = by_id.get(uid)
        if profile is not None:
            candidates.append(_user_with_profile(uid, account, profile))
        else:
            candidates.append(_login_only_user(uid, account))

    # The auth service keeps one account per email. Let a person pick.
    emails = Counter(row.email for row, user in candidates if user is not None)
    for row, user in candidates:
        if user is not None and emails[row.email] > 1:
            row.action = SKIP
            row.problems.append("duplicate email")
            user = None
        plan.rows.append(row)
        if user is not None:
            plan.users.append(user)

    for uid, profile in by_id.items():
        if uid in seen:
            continue
        plan.rows.append(
            ReportRow(
                legacy_uid=uid,
                email=_clean_email(profile.get("email")),
                role=str(profile.get("role") or ""),
                problems=["no Firebase login"],
            )
        )
    return plan


def _user_with_profile(
    uid: str, account: dict[str, Any], profile: dict[str, Any]
) -> tuple[ReportRow, dict[str, Any] | None]:
    role = str(profile.get("role") or "")
    row = ReportRow(legacy_uid=uid, role=role)
    email = _login_email(account, profile, row)
    if not email:
        return row, None
    if role not in ROLES:
        row.problems.append(f"unknown role {role!r}")
        return row, None
    # A custom staff role is sent as role "custom" plus the role's id (its key);
    # the auth service looks it up in its roles table.
    custom_role_id = str(profile.get("custom_role_id") or "").strip() or None
    if role == "custom" and not custom_role_id:
        row.problems.append("role custom without custom_role_id")
        return row, None

    approval_status = profile.get("approval_status")
    if approval_status is not None and approval_status not in APPROVAL_STATUSES:
        row.problems.append(f"unknown approval_status {approval_status!r}, sent as empty")
        approval_status = None

    first_name, last_name = _names(profile, account)
    user: dict[str, Any] = {
        "legacy_uid": uid,
        "email": email,
        "first_name": first_name,
        "last_name": last_name,
        "role": role,
        "custom_role_id": custom_role_id if role == "custom" else None,
        "product_id": profile.get("product_id"),
        "university_id": profile.get("university_id"),
        "batch_id": profile.get("batch_id"),
        "niat_id": profile.get("niat_id"),
        # Firestore keeps it as mobile_no (+91...); the auth service wants 10 digits.
        "mobile_number": ten_digit_mobile(profile.get("mobile_no") or profile.get("mobile_number"))
        or None,
        "profile_completed": profile.get("profile_completed") is not False,
        "approval_status": approval_status,
        "is_active": not account.get("disabled", False),
        "created_at": _created_at(profile, account),
    }
    if role != "student":
        # The staff first-login profile: the auth service needs it to let them in.
        user["employee_id"] = str(profile.get("employee_id") or "").strip() or None
        user["phone_verified"] = bool(profile.get("phone_verified"))
    user.update(_password(account, row))
    row.action = IMPORT
    return row, user


def _login_only_user(uid: str, account: dict[str, Any]) -> tuple[ReportRow, dict[str, Any] | None]:
    # The auth service imports these as students with profile_completed = false.
    row = ReportRow(legacy_uid=uid, role="student")
    email = _login_email(account, None, row)
    if not email:
        return row, None
    user: dict[str, Any] = {"legacy_uid": uid, "email": email}
    first_name, last_name = _split_name(account.get("displayName"))
    if first_name:
        user["first_name"] = first_name
        user["last_name"] = last_name
    user.update(_password(account, row))
    row.action = IMPORT_WITHOUT_PROFILE
    return row, user


def _login_email(account: dict[str, Any], profile: dict[str, Any] | None, row: ReportRow) -> str:
    """The Firebase login email (the one people sign in with), else the profile's."""
    login = _clean_email(account.get("email"))
    stored = _clean_email(profile.get("email")) if profile else ""
    if login and stored and login != stored:
        row.problems.append("Firestore email differs from the login email; using the login email")
    row.email = login or stored
    if not row.email:
        row.problems.append("no email")
    return row.email


def _password(account: dict[str, Any], row: ReportRow) -> dict[str, str]:
    password_hash = account.get("passwordHash")
    salt = account.get("salt")
    if password_hash and salt:
        row.has_password = True
        return {"firebase_password_hash": password_hash, "firebase_salt": salt}
    if password_hash or salt:
        row.problems.append("password hash without salt; imported without a password")
    return {}


def _names(profile: dict[str, Any], account: dict[str, Any]) -> tuple[str, str]:
    first_name = str(profile.get("first_name") or "").strip()
    last_name = str(profile.get("last_name") or "").strip()
    if first_name or last_name:
        return first_name, last_name
    return _split_name(profile.get("name") or account.get("displayName"))


def _split_name(value: Any) -> tuple[str, str]:
    parts = str(value or "").strip().split(None, 1)
    if not parts:
        return "", ""
    return parts[0], parts[1] if len(parts) > 1 else ""


def _clean_email(value: Any) -> str:
    return str(value or "").strip().lower()


def _created_at(profile: dict[str, Any], account: dict[str, Any]) -> str | None:
    stored = profile.get("created_at")
    if isinstance(stored, datetime):
        return stored.isoformat()
    if stored:
        return str(stored)
    # Firebase exports createdAt as milliseconds in a string.
    millis = str(account.get("createdAt") or "")
    if not millis.isdigit():
        return None
    return datetime.fromtimestamp(int(millis) / 1000, tz=timezone.utc).isoformat()


# ----- output ------------------------------------------------------------------


def write_report(plan: MigrationPlan, path: str | Path) -> None:
    """One row per user: what happens to them and any problem. No hashes."""
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=REPORT_COLUMNS)
        writer.writeheader()
        for row in plan.rows:
            writer.writerow(
                {
                    "legacy_uid": row.legacy_uid,
                    "email": row.email,
                    "role": row.role,
                    "action": row.action,
                    "has_password": "yes" if row.has_password else "no",
                    "problems": "; ".join(row.problems),
                }
            )


def format_summary(plan: MigrationPlan) -> str:
    with_problems = sum(1 for row in plan.rows if row.problems)
    no_login = sum(1 for row in plan.rows if "no Firebase login" in row.problems)
    with_password = sum(1 for row in plan.rows if row.action != SKIP and row.has_password)
    lines = [
        f"Firebase logins:          {plan.logins}",
        f"Firestore profiles:       {plan.profiles}",
        f"To import:                {len(plan.users)}",
        f"  with a profile:         {plan.count(IMPORT)}",
        f"  login only (students):  {plan.count(IMPORT_WITHOUT_PROFILE)}",
        f"  with a password:        {with_password}",
        f"Skipped:                  {plan.count(SKIP)}",
        f"  profile without login:  {no_login}",
        f"Rows with a problem:      {with_problems}",
    ]
    return "\n".join(lines)


# What POST /internal/users/import answers: counts, and a problems list of
# {legacy_uid, email, result, reason} (result: created, updated,
# matched_existing or skipped). It never carries password hashes.
IMPORT_COUNTS = ("total", "created", "updated", "matched_existing", "skipped")


def format_import_results(results: list[dict[str, Any]]) -> str:
    """The import's own counts (summed over the batches) and its problem lines."""
    totals = {name: 0 for name in IMPORT_COUNTS}
    problems: list[dict[str, Any]] = []
    for result in results:
        for name in IMPORT_COUNTS:
            value = result.get(name)
            if isinstance(value, int):
                totals[name] += value
        found = result.get("problems")
        if isinstance(found, list):
            problems.extend(item for item in found if isinstance(item, dict))

    lines = [f"{name + ':':<18}{totals[name]}" for name in IMPORT_COUNTS]
    lines.append(f"{'problems:':<18}{len(problems)}")
    for item in problems:
        lines.append(
            "  {result} {legacy_uid} {email}: {reason}".format(
                result=item.get("result") or "?",
                legacy_uid=item.get("legacy_uid") or "-",
                email=item.get("email") or "-",
                reason=item.get("reason") or "",
            )
        )
    return "\n".join(lines)


# ----- apply -------------------------------------------------------------------


def apply_plan(
    plan: MigrationPlan,
    client: AuthServiceClient,
    catalog: dict[str, list[dict[str, Any]]],
    roles: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    Sync the catalog, then the custom roles, then import the users in batches
    of 500. Returns each batch's answer.

    Roles go before users: a custom-role user is imported with a role id the
    auth service must already have.
    """
    try:
        client.sync_catalog(catalog)
    except InfrastructureError as exc:
        raise MigrationError(f"Catalog sync failed, no users were sent: {exc.detail}") from exc
    try:
        client.sync_roles(roles)
    except InfrastructureError as exc:
        raise MigrationError(f"Role sync failed, no users were sent: {exc.detail}") from exc

    results = []
    for start in range(0, len(plan.users), USER_IMPORT_BATCH_SIZE):
        end = start + USER_IMPORT_BATCH_SIZE
        batch = plan.users[start:end]
        number = start // USER_IMPORT_BATCH_SIZE + 1
        try:
            results.append(client.import_users(batch))
        except InfrastructureError as exc:
            raise MigrationError(
                f"Batch {number} (users {start + 1}-{start + len(batch)}) failed: {exc.detail}. "
                f"The {start} users before it were sent."
            ) from exc
    return results
