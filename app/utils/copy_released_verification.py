"""
One-time copy of the "verify your account" list to challazo-auth-service.

The backend used to mark released accounts with ``verification_required: true``
on ``users/{id}``; the auth service now owns that popup. This sends every
still-unverified released account's email to
``POST /internal/users/verification-required`` in chunks of 500.

Run from the repo root:

    python -m app.utils.copy_released_verification --env-file .env.development.local
    python -m app.utils.copy_released_verification --apply --env-file .env.development.local

Without --apply it is a dry run: it prints how many users and the emails it
would send, and sends nothing. Firestore is only read, never changed.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any

CHUNK_SIZE = 500


def released_emails(users: list[dict[str, Any]]) -> list[str]:
    """Emails of users asked to verify whose email is not verified yet, in order, no repeats."""
    emails: list[str] = []
    for user in users:
        if user.get("verification_required") is not True or user.get("email_verified") is True:
            continue
        email = str(user.get("email") or "").strip().lower()
        if email and email not in emails:
            emails.append(email)
    return emails


def copy_emails(client: Any, emails: list[str]) -> dict[str, int]:
    """Send the emails in chunks and add up what the auth service reports."""
    totals = {"updated": 0, "not_found": 0}
    for start in range(0, len(emails), CHUNK_SIZE):
        result = client.mark_verification_required(emails[start : start + CHUNK_SIZE])
        for key in totals:
            value = result.get(key, 0)
            # not_found may come back as the list of emails instead of a count.
            totals[key] += len(value) if isinstance(value, list) else int(value or 0)
    return totals


def main(argv: list[str] | None = None, firebase: Any = None, client: Any = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Send the emails. Without it the script only prints them (dry run).",
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="Load Firebase and auth service settings from this file first.",
    )
    args = parser.parse_args(argv)

    if args.env_file:
        from dotenv import load_dotenv

        load_dotenv(args.env_file, override=False)

    configured = (
        os.getenv("AUTH_SERVICE_URL", "").strip()
        and os.getenv("AUTH_SERVICE_INTERNAL_SECRET", "").strip()
    )
    if args.apply and client is None and not configured:
        print(
            "Error: --apply needs AUTH_SERVICE_URL and AUTH_SERVICE_INTERNAL_SECRET",
            file=sys.stderr,
        )
        return 2

    if firebase is None:
        from app.services.firebase import FirebaseService

        firebase = FirebaseService()
    users = firebase.query_collection("users", "verification_required", "==", True)
    emails = released_emails(users)

    print(f"Users to copy: {len(emails)}")
    for email in emails:
        print(f"  {email}")

    if not args.apply:
        print("Dry run: nothing was sent. Run again with --apply to send them.")
        return 0
    if not emails:
        return 0

    if client is None:
        from app.services.auth_service_client import AuthServiceClient

        client = AuthServiceClient()
    from app.services.auth_service_client import AuthServiceCallError

    try:
        totals = copy_emails(client, emails)
    except AuthServiceCallError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Updated: {totals['updated']}, not found: {totals['not_found']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
