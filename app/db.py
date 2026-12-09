import os

DEFAULT_DATABASE_URL = "postgresql+asyncpg://gateway:gateway@localhost:5434/gateway"


def database_url() -> str:
    """Where Postgres is. Compose sets DATABASE_URL; the default is for running on the host."""
    return os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)
