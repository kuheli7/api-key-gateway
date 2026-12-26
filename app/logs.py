"""Log set-up. Nothing here logs keys on purpose; this hides one that gets in by accident, for
example inside an exception's text (DESIGN.md section 2.2, "Secrets in logs")."""

import logging
import os
import re

KEY = re.compile(r"(qk_[a-z0-9]{12}_)[A-Za-z0-9_-]+")


def mask(text: str) -> str:
    text = KEY.sub(r"\1***", text)  # the key_id is public and useful, so it stays
    for name in ("ADMIN_TOKEN", "KEY_PEPPER"):
        if secret := os.environ.get(name):
            text = text.replace(secret, "***")
    return text


class MaskingFormatter(logging.Formatter):
    """Masks the finished line, traceback included. A logging.Filter would only see the message."""

    def format(self, record: logging.LogRecord) -> str:
        return mask(super().format(record))


def set_up_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(MaskingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(handler)
    # uvicorn logs tracebacks too, through a handler of its own. Send its lines through ours.
    server_log = logging.getLogger("uvicorn")
    server_log.handlers.clear()
    server_log.propagate = True
