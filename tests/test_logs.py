"""Secrets never reach the logs (DESIGN.md section 2.2)."""

import io
import logging

from app.keys import generate_key
from app.logs import MaskingFormatter, mask
from tests.conftest import TEST_ADMIN_TOKEN, TEST_PEPPER


def test_mask_keeps_only_the_public_part() -> None:
    new = generate_key()
    assert mask(f"bad key {new.api_key}, sorry") == f"bad key qk_{new.key_id}_***, sorry"
    assert mask(f"token={TEST_ADMIN_TOKEN} pepper={TEST_PEPPER}") == "token=*** pepper=***"
    assert mask("quota:1234:2026-12 failed") == "quota:1234:2026-12 failed"


def test_tracebacks_are_masked_too() -> None:
    new = generate_key()
    out = io.StringIO()
    handler = logging.StreamHandler(out)
    handler.setFormatter(MaskingFormatter())
    log = logging.Logger("test")
    log.addHandler(handler)
    try:
        raise ValueError(f"cannot use {new.api_key}")
    except ValueError:
        log.exception("failed for %s", new.api_key)
    assert "Traceback" in out.getvalue()
    assert new.secret not in out.getvalue()
    assert out.getvalue().count(f"qk_{new.key_id}_***") == 2
