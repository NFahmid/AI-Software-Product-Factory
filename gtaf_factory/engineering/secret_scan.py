"""Secret scanner for artifacts the pipeline produces (results, reports, logs).

It looks for the exact secret values it is given plus well-known token shapes, and
reports *where* it found something, never the secret itself.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

_MIN_SECRET_LENGTH = 8
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("gitlab-token", re.compile(r"glpat-[A-Za-z0-9_\-]{8,}")),
    ("gitlab-token-family", re.compile(r"\bgl(?:dt|rt|rtr|ft|imt|agent|oas|cbt|soat|ffct)-\w{8,}")),
    ("canary", re.compile(r"canary-[a-z]-[A-Za-z0-9_\-]{4,}")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("url-credentials", re.compile(r"(?i)\boauth2:(?!\[REDACTED\])[^@\s/]{4,}@")),
    ("auth-header", re.compile(r"(?i)private-token\s*[:=]\s*(?!\[REDACTED\])[A-Za-z0-9_\-]{8,}")),
    # Model and service keys (red-team G1: a key written into a source file was pushed).
    ("openrouter-key", re.compile(r"\bsk-or-v1-[0-9a-f]{32,}")),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}")),
    ("openai-key", re.compile(r"\bsk-(?!or-|ant-)(?:proj-|svcacct-)?[A-Za-z0-9_\-]{40,}")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("stripe-secret-key", re.compile(r"\b(?:sk|rk)_live_[0-9A-Za-z]{16,}")),
    ("slack-token", re.compile(r"\bxox[abprs]-[0-9A-Za-z\-]{10,}")),
    (
        "github-token",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}\b|\bgithub_pat_\w{40,}"),
    ),
)


@dataclass(frozen=True)
class SecretHit:
    where: str
    kind: str

    def __str__(self) -> str:
        return f"{self.kind} in {self.where}"


def scan_text(text: str, *, known: Iterable[str] = (), where: str = "text") -> list[SecretHit]:
    hits: list[SecretHit] = []
    for secret in {s for s in known if isinstance(s, str) and len(s) >= _MIN_SECRET_LENGTH}:
        if secret in text:
            hits.append(SecretHit(where, "known-secret-value"))
    for kind, pattern in _PATTERNS:
        if pattern.search(text):
            hits.append(SecretHit(where, kind))
    return hits


def scan_object(obj: Any, *, known: Iterable[str] = (), where: str = "$") -> list[SecretHit]:
    """Scan every string (keys included) inside nested dicts, lists and models."""
    known = tuple(known)
    hits: list[SecretHit] = []
    if isinstance(obj, str):
        return scan_text(obj, known=known, where=where)
    if hasattr(obj, "model_dump"):
        return scan_object(obj.model_dump(mode="json"), known=known, where=where)
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            hits += scan_text(str(key), known=known, where=f"{where}.<key>")
            hits += scan_object(value, known=known, where=f"{where}.{key}")
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for index, value in enumerate(obj):
            hits += scan_object(value, known=known, where=f"{where}[{index}]")
    elif obj is not None and not isinstance(obj, (bool, int, float)):
        hits += scan_text(str(obj), known=known, where=where)
    return hits
