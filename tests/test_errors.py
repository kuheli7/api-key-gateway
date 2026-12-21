"""Every error has the same JSON shape (DESIGN.md section 4.4), and every response a request id."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.errors import ApiError, install_error_handling
from app.main import app

SHAPE = {"error", "message", "request_id", "details"}


def test_request_id_is_made_by_the_server() -> None:
    client = TestClient(app)
    first = client.get("/healthz", headers={"X-Request-ID": "chosen-by-client"})
    second = client.get("/healthz")
    assert first.headers["X-Request-ID"] != "chosen-by-client"
    assert first.headers["X-Request-ID"] != second.headers["X-Request-ID"]


def test_framework_errors_use_the_shape() -> None:
    client = TestClient(app)
    missing = client.get("/no-such-route")
    assert missing.status_code == 404
    assert set(missing.json()) == SHAPE
    assert missing.json()["error"] == "not_found"
    assert missing.json()["request_id"] == missing.headers["X-Request-ID"]

    wrong_method = client.delete("/healthz")
    assert wrong_method.status_code == 405
    assert wrong_method.json()["error"] == "method_not_allowed"


def test_validation_error_uses_the_shape(client: TestClient, admin_headers: dict[str, str]) -> None:
    response = client.post("/admin/plans", headers=admin_headers, json={"name": "Big Plan"})
    assert response.status_code == 422
    body = response.json()
    assert set(body) == SHAPE
    assert body["error"] == "invalid_request"
    problems = body["details"]["problems"]
    assert {"loc", "msg", "type"} == set(problems[0])
    assert "Big Plan" not in response.text  # the client's input is not echoed back


def test_unexpected_error_hides_its_message() -> None:
    test_app = FastAPI()
    install_error_handling(test_app)

    @test_app.get("/boom")
    def boom() -> None:
        raise RuntimeError("database password is hunter2")

    @test_app.get("/teapot")
    def teapot() -> None:
        raise ApiError(418, "teapot", "I am a teapot", {"why": "test"}, {"X-Extra": "1"})

    client = TestClient(test_app, raise_server_exceptions=False)
    crash = client.get("/boom")
    assert crash.status_code == 500
    assert crash.json()["error"] == "internal_error"
    assert "hunter2" not in crash.text

    custom = client.get("/teapot")
    assert custom.status_code == 418
    assert custom.json()["details"] == {"why": "test"}
    assert custom.headers["X-Extra"] == "1"
    assert custom.headers["X-Request-ID"] == custom.json()["request_id"]
