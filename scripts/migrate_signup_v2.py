"""
Put existing students on a product for Signup V2.

Run from the repo root:

    python scripts/migrate_signup_v2.py                       # dry run, writes nothing
    python scripts/migrate_signup_v2.py --apply               # writes
    python scripts/migrate_signup_v2.py --non-niat-product "NxtWave Launchpad"
    python scripts/migrate_signup_v2.py --env-file .env.development.local

See app/utils/signup_v2_migration.py for the rules.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.utils.signup_v2_migration import (  # noqa: E402
    DEFAULT_NON_NIAT_PRODUCT,
    MigrationError,
    format_report,
    migrate_students,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the changes. Without it the script only reports (dry run).",
    )
    parser.add_argument(
        "--non-niat-product",
        default=DEFAULT_NON_NIAT_PRODUCT,
        help=f'Product for "Non NIAT" students (default "{DEFAULT_NON_NIAT_PRODUCT}").',
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="Load Firebase settings from this file first (for example .env.development.local).",
    )
    args = parser.parse_args(argv)

    if args.env_file:
        from dotenv import load_dotenv

        load_dotenv(args.env_file, override=False)

    from app.services.firebase import FirebaseService

    try:
        result = migrate_students(
            FirebaseService(),
            apply=args.apply,
            non_niat_product=args.non_niat_product,
        )
    except MigrationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(format_report(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
