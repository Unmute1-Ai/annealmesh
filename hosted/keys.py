"""API-key generation and hashing.

Plaintext keys exist only at mint time (returned once to the admin) and in
the request that carries them; storage holds SHA-256 hashes only.
"""
from __future__ import annotations

import hashlib
import secrets

KEY_PREFIX = "am_"


def generate_api_key() -> str:
    """Mint a secrets-quality key: ``am_`` + 256 bits of URL-safe entropy."""
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_api_key(key: str) -> str:
    """SHA-256 hex digest of the plaintext key — the only stored form."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()
