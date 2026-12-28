"""
Copy Challazo's Firebase users to challazo-auth-service.

Run from the repo root:

    firebase auth:export users.json --format=JSON --project <project-id>
    python scripts/migrate_users_to_auth_service.py users.json --env-file .env.development.local
    python scripts/migrate_users_to_auth_service.py users.json --apply --env-file ...

Without --apply it is a dry run: it prints a summary and writes the CSV report,
and sends nothing. With --apply it first sends the catalog (products,
universities, batches), then the custom staff roles, then the users in batches
of 500, to AUTH_SERVICE_URL with AUTH_SERVICE_INTERNAL_SECRET.

Password hashes are never printed or written to the report. See
app/utils/auth_service_user_migration.py for the rules.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.utils.auth_service_user_migration import (  # noqa: E402
    MigrationError,
    apply_plan,
    build_plan,
    format_import_results,
    format_summary,
    load_auth_export,
    write_report,
)

DEFAULT_REPORT = "auth_service_migration_report.csv"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    parser.add_argument("export", help="Firebase auth export (firebase auth:export --format=JSON)")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Send the catalog and the users. Without it the script only reports (dry run).",
    )
    parser.add_argument(
        "--report",
        default=DEFAULT_REPORT,
        help=f"Where to write the CSV report (default {DEFAULT_REPORT}).",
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

    if args.apply and not (
        os.getenv("AUTH_SERVICE_URL", "").strip()
        and os.getenv("AUTH_SERVICE_INTERNAL_SECRET", "").strip()
    ):
        print(
            "Error: --apply needs AUTH_SERVICE_URL and AUTH_SERVICE_INTERNAL_SECRET",
            file=sys.stderr,
        )
        return 2

    from app.services.firebase import FirebaseService

    try:
        auth_users = load_auth_export(args.export)
        firebase = FirebaseService()
        plan = build_plan(auth_users, firebase.get_collection("users"))
    except MigrationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    write_report(plan, args.report)
    print(format_summary(plan))
    print(f"Report: {args.report}")

    if not args.apply:
        print("Dry run: nothing was sent. Run again with --apply to import.")
        return 0

    from app.services.access_service import AccessService
    from app.services.auth_service_client import AuthServiceClient
    from app.services.product_service import ProductService
    from app.services.university_service import UniversityService

    client = AuthServiceClient()
    universities = UniversityService(firebase=firebase, catalog=client)
    catalog = {
        "products": ProductService(firebase=firebase, catalog=client).list_products(),
        "universities": universities.list_universities(),
        "batches": universities.list_batches(),
    }
    roles = AccessService(firebase=firebase, auth_service=client).roles_for_sync()
    try:
        results = apply_plan(plan, client, catalog, roles)
    except MigrationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(
        f"Catalog sent: {len(catalog['products'])} products, "
        f"{len(catalog['universities'])} universities, {len(catalog['batches'])} batches"
    )
    print(f"Roles sent: {len(roles)}")
    print(f"Sent {len(plan.users)} users in {len(results)} batches. The auth service reports:")
    print(format_import_results(results))
    return 0


if __name__ == "__main__":
    sys.exit(main())
