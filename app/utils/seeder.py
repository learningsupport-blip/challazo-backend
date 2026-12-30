"""
Database seeder - Initialize default data
"""

import logging
import os

from app.services.firebase import FirebaseService


logger = logging.getLogger(__name__)


def seed_on_startup_enabled() -> bool:
    """
    Whether lifespan should run ``DatabaseSeeder.seed_all``.

    Default **true** preserves today's seed-on-startup behaviour. Set
    ``SEED_ON_STARTUP=false`` in production once bootstrap data exists
    (Phase 8).
    """
    return os.getenv("SEED_ON_STARTUP", "true").lower() in ("1", "true", "yes")


class DatabaseSeeder:
    """
    Seeder for initializing database with bootstrap data.

    On startup this ensures the built-in Admin role, the default products and
    the Profile Password exist. Logins are not seeded here: the auth service
    seeds the Super Admin, and its ``users`` doc is mirrored on first login.
    """

    def __init__(self, firebase: FirebaseService | None = None):
        self.firebase = firebase or FirebaseService()

    def seed_all(self) -> bool:
        """
        Run all seeding operations.

        Returns:
            True if all successful
        """
        try:
            logger.info("Starting database seeding...")
            self._seed_builtin_admin_role()
            self._seed_products()
            self._seed_profile_password()
            self._backfill_legacy_users()
            logger.info("Database seeding completed successfully!")
            return True
        except Exception as e:
            logger.error("Error during seeding: %s", str(e))
            raise

    def _seed_builtin_admin_role(self) -> None:
        """Admin stays assignable, and the built-in Student role stays listed."""
        try:
            from app.services.access_service import AccessService

            AccessService(firebase=self.firebase).seed_builtin_admin_role()
        except Exception as e:
            logger.warning("Could not seed the Admin role: %s", str(e))

    def _seed_products(self) -> None:
        """Default products (NIAT, NxtWave Academy, NxtWave Launchpad, General), by name."""
        try:
            from app.services.product_service import ProductService

            created = ProductService(firebase=self.firebase).seed_defaults()
            if created:
                logger.info("Seeded products: %s", ", ".join(created))
        except Exception as e:
            logger.warning("Could not seed products: %s", str(e))

    def _seed_profile_password(self) -> None:
        """Idempotently seed admin Profile Password (default ``12345678``)."""
        try:
            from app.services.app_settings_service import AppSettingsService

            AppSettingsService(firebase=self.firebase).ensure_default_profile_password()
        except Exception as e:
            logger.warning("Could not seed admin Profile Password: %s", str(e))

    def _backfill_legacy_users(self) -> None:
        try:
            from app.utils.backfill_user_verification import (
                backfill_legacy_user_verification,
            )

            backfill_legacy_user_verification(self.firebase)
        except Exception as e:
            logger.warning("Could not backfill user verification fields: %s", str(e))
