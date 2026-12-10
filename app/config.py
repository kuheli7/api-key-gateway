"""Settings read from environment variables."""

import os

DEFAULT_ADMIN_TOKEN = "dev-admin-token"


def key_pepper() -> bytes:
    """The secret mixed into every key hash (DESIGN.md section 2). It is never in the database."""
    value = os.environ.get("KEY_PEPPER", "")
    if not value:
        raise RuntimeError("KEY_PEPPER is not set")
    return value.encode()


def admin_token() -> str:
    """The shared operator token, sent in the X-Admin-Token header."""
    return os.environ.get("ADMIN_TOKEN", DEFAULT_ADMIN_TOKEN)
