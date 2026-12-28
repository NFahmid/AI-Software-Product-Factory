"""Deterministic content hashing for artefacts.

`json.dumps(..., sort_keys=True)` is used as the canonical serialization:
it guarantees dict key order never affects the hash, and
`separators=(",", ":")` removes incidental whitespace differences so only
the actual data affects the digest. This is sufficient canonicalization for
JSONB content built from Python's own `dict`/`list`/`str`/`int`/`float`/
`bool`/`None` types (everything `Artefact.content` can hold) — it is not a
general JSON Canonicalization Scheme (RFC 8785) implementation, which
isn't needed here since content never round-trips through a different
JSON library before being hashed.
"""

import hashlib
import json
from typing import Any


def canonical_json(content: dict[str, Any]) -> str:
    """Serialize ``content`` so that equivalent dicts always produce identical output."""
    return json.dumps(content, sort_keys=True, separators=(",", ":"), default=str)


def calculate_content_hash(content: dict[str, Any]) -> str:
    """Return the SHA-256 hex digest of ``content``'s canonical JSON serialization."""
    canonical = canonical_json(content)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
