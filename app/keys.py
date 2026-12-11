"""API key format and hashing (DESIGN.md section 2, "Key format and storage").

A key looks like qk_<key_id>_<secret>. key_id is public and is how we find the row.
Only HMAC-SHA256(pepper, secret) is stored, so a database dump holds no usable key.
"""

import hashlib
import hmac
import secrets
import string
from dataclasses import dataclass

PREFIX = "qk"
# No "_" in key_id, so the key can always be split back into its parts.
KEY_ID_ALPHABET = string.ascii_lowercase + string.digits
KEY_ID_LENGTH = 12


@dataclass(frozen=True)
class NewKey:
    key_id: str
    secret: str

    @property
    def api_key(self) -> str:
        """The full key. Shown to the caller once, at creation, and never stored."""
        return f"{PREFIX}_{self.key_id}_{self.secret}"


def generate_key() -> NewKey:
    key_id = "".join(secrets.choice(KEY_ID_ALPHABET) for _ in range(KEY_ID_LENGTH))
    secret = secrets.token_urlsafe(32)  # 32 random bytes, base64url
    return NewKey(key_id=key_id, secret=secret)


def hash_secret(secret: str, pepper: bytes) -> bytes:
    """What goes in api_keys.secret_hash: 32 bytes."""
    return hmac.new(pepper, secret.encode(), hashlib.sha256).digest()


def parse_key(api_key: str) -> tuple[str, str] | None:
    """Split qk_<key_id>_<secret> into (key_id, secret). None if it is not in that shape."""
    parts = api_key.split("_", 2)  # the secret may itself contain "_", so split twice only
    if len(parts) != 3 or parts[0] != PREFIX:
        return None
    key_id, secret = parts[1], parts[2]
    if len(key_id) != KEY_ID_LENGTH or not set(key_id) <= set(KEY_ID_ALPHABET) or not secret:
        return None
    return key_id, secret
