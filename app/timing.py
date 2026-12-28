"""How long each step of the gateway takes, for the load test (DESIGN.md G4).

With DEBUG_TIMING=1, a served quote has a header like
    Server-Timing: gw;dur=4.10, key;dur=1.20, limit;dur=0.60, write;dur=2.30
in milliseconds. "gw" is the sum: everything the gateway adds. Building the quote is not in it.
"""

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import Request, Response


@contextmanager
def timed(request: Request, step: str) -> Iterator[None]:
    start = time.perf_counter()
    yield
    # Only reached if the step worked. A request that failed gets no header anyway.
    steps: dict[str, float] = getattr(request.state, "steps", {})
    steps[step] = (time.perf_counter() - start) * 1000
    request.state.steps = steps


def add_timing_header(request: Request, response: Response) -> None:
    if os.environ.get("DEBUG_TIMING") != "1":  # off by default: customers don't need to see this
        return
    steps: dict[str, float] = request.state.steps
    parts = {"gw": sum(steps.values()), **steps}
    response.headers["Server-Timing"] = ", ".join(f"{k};dur={ms:.2f}" for k, ms in parts.items())
