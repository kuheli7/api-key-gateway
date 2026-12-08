import socket

from fastapi import FastAPI

app = FastAPI(title="API-key gateway")

# The container's hostname, so a response shows which instance behind nginx served it.
INSTANCE = socket.gethostname()


@app.get("/healthz")
def healthz() -> dict[str, str]:
    """Liveness check: the process is up and answering."""
    return {"status": "ok", "instance": INSTANCE}
