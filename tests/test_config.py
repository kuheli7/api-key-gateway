"""Startup refuses to run without its secrets, and refuses the compose dev values outside dev."""

import pytest
from fastapi.testclient import TestClient

from app.config import DEV_ADMIN_TOKEN, DEV_KEY_PEPPER, check_settings
from app.main import app


def set_env(monkeypatch: pytest.MonkeyPatch, **values: str | None) -> None:
    for name, value in values.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


@pytest.mark.parametrize("missing", ["KEY_PEPPER", "ADMIN_TOKEN"])
def test_missing_secret_stops_startup(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    set_env(monkeypatch, **{missing: None})
    with pytest.raises(RuntimeError, match=f"{missing} is not set"):
        check_settings()


def test_app_does_not_start_without_admin_token(monkeypatch: pytest.MonkeyPatch) -> None:
    set_env(monkeypatch, ADMIN_TOKEN=None)
    with pytest.raises(RuntimeError, match="ADMIN_TOKEN is not set"), TestClient(app):
        pass


@pytest.mark.parametrize("app_env", [None, "prod", "production", "DEV"])
def test_dev_values_refused_outside_dev(
    monkeypatch: pytest.MonkeyPatch, app_env: str | None
) -> None:
    set_env(monkeypatch, APP_ENV=app_env, KEY_PEPPER="real-pepper", ADMIN_TOKEN=DEV_ADMIN_TOKEN)
    with pytest.raises(RuntimeError, match="ADMIN_TOKEN has the dev value"):
        check_settings()
    set_env(monkeypatch, KEY_PEPPER=DEV_KEY_PEPPER, ADMIN_TOKEN="real-token")
    with pytest.raises(RuntimeError, match="KEY_PEPPER has the dev value"):
        check_settings()


def test_dev_values_allowed_in_dev(monkeypatch: pytest.MonkeyPatch) -> None:
    set_env(monkeypatch, APP_ENV="dev", KEY_PEPPER=DEV_KEY_PEPPER, ADMIN_TOKEN=DEV_ADMIN_TOKEN)
    check_settings()


def test_real_values_work_in_prod(monkeypatch: pytest.MonkeyPatch) -> None:
    set_env(monkeypatch, APP_ENV=None, KEY_PEPPER="real-pepper", ADMIN_TOKEN="real-token")
    check_settings()
