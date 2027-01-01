"""Random 6-digit codes (team join codes)."""

from __future__ import annotations

import secrets


def generate_otp() -> str:
    """Cryptographically random 6-digit code (000000-999999, zero-padded)."""
    return f"{secrets.randbelow(1_000_000):06d}"
