"""
One-time copy of the Super Admin Profile Password to challazo-auth-service.

The backend used to keep it in Firestore ``app_settings/security`` as a
PBKDF2-HMAC-SHA256 hash; the auth service keeps it now. This sends the stored
salt, hash and iteration count to
``POST /internal/settings/profile-password/import``, so the password stays the
same. The salt is a hex string that was hashed as its UTF-8 text (not decoded
from hex), and the hash is the hex digest (32 bytes).

Run from the repo root:

    python -m app.utils.copy_profile_password --env-file .env.development.local
    python -m app.utils.copy_profile_password --apply --env-file .env.development.local

Without --apply it is a dry run: it prints whether a password was found,
whether it is the default and the iterations, and sends nothing. The salt and
the hash are never printed. Firestore is only read, never changed.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any

SETTINGS_COLLECTION = "app_settings"
SECURITY_DOC_ID = "security"
DEFAULT_ITERATIONS = 120000
_SECRET_KEYS = ("salt", "hash")


def iterations_from_env() -> int:
    raw = os.getenv("PROFILE_PASSWORD_PBKDF2_ITERATIONS", "").strip()
    return int(raw) if raw else DEFAULT_ITERATIONS


def stored_password(doc: dict[str, Any] | None) -> dict[str, Any] | None:
    """What the auth service import needs, or None when Firestore has no password."""
    doc = doc or {}
    salt = doc.get("profile_password_salt")
    password_hash = doc.get("profile_password_hash")
    if not salt or not password_hash:
        return None
    return {
        "salt": salt,
        "hash": password_hash,
        "iterations": iterations_from_env(),
        "is_default": doc.get("is_default_profile_password") is True,
    }


def main(argv: list[str] | None = None, firebase: Any = None, client: Any = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Send the password. Without it the script only reports what it found (dry run).",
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
    stored = stored_password(firebase.get_document(SETTINGS_COLLECTION, SECURITY_DOC_ID))

    if stored is None:
        print("Profile Password found: no")
        print("Nothing to copy.")
        return 0
    print("Profile Password found: yes")
    print(f"Default password: {'yes' if stored['is_default'] else 'no'}")
    print(f"Iterations: {stored['iterations']}")

    if stored["is_default"]:
        print("It is still the default, so there is nothing to copy.")
        return 0
    if not args.apply:
        print("Dry run: nothing was sent. Run again with --apply to send it.")
        return 0

    if client is None:
        from app.services.auth_service_client import AuthServiceClient

        client = AuthServiceClient()
    from app.services.auth_service_client import AuthServiceCallError

    try:
        result = client.import_profile_password(stored)
    except AuthServiceCallError as exc:
        if exc.code == "PROFILE_PASSWORD_ALREADY_SET":
            print("The auth service already has a changed Profile Password, nothing copied.")
            return 0
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    shown = {key: value for key, value in result.items() if key not in _SECRET_KEYS}
    print(f"Copied. The auth service answered: {shown}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
