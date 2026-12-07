from fastapi import FastAPI

app = FastAPI(title="API-key gateway")


@app.get("/healthz")
def healthz() -> dict[str, str]:
    """Liveness check: the process is up and answering. Used by docker compose and nginx."""
    return {"status": "ok"}
