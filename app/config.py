"""Settings read from environment variables (DESIGN.md section 2.2, "Missing secrets")."""

import os

# The values written in docker-compose.yml. They are fine for local development only.
DEV_KEY_PEPPER = "dev-pepper-change-me"
DEV_ADMIN_TOKEN = "dev-admin-token"


def app_env() -> str:
    """'dev' only when APP_ENV is exactly 'dev'. Anything else, or nothing, counts as 'prod'."""
    return "dev" if os.environ.get("APP_ENV") == "dev" else "prod"


def required(name: str, dev_value: str) -> str:
    """A setting that must be set. In prod, the dev value from docker-compose.yml is refused."""
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError(f"{name} is not set")
    if value == dev_value and app_env() != "dev":
        raise RuntimeError(f"{name} has the dev value from docker-compose.yml outside APP_ENV=dev")
    return value


def key_pepper() -> bytes:
    """The secret mixed into every key hash. It is never in the database."""
    return required("KEY_PEPPER", DEV_KEY_PEPPER).encode()


def admin_token() -> str:
    """The shared operator token, sent in the X-Admin-Token header. There is no default."""
    return required("ADMIN_TOKEN", DEV_ADMIN_TOKEN)


DEFAULT_REDIS_URL = "redis://localhost:6380/0"


def redis_url() -> str:
    """Where Redis is. Compose sets REDIS_URL; the default is for running on the host."""
    return os.environ.get("REDIS_URL", DEFAULT_REDIS_URL)


def check_settings() -> None:
    """Called at startup, so a missing secret stops the app at once, not at the first request."""
    key_pepper()
    admin_token()
