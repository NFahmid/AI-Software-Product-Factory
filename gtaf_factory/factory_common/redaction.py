"""Secret redaction for every channel the GitLab integration writes to.

Two layers, applied together:

1. *Registered secrets* - exact token values (read/write/MR credentials) are
   registered with a ``Redactor`` and masked wherever they appear.
2. *Patterns* - ``glpat-...`` style tokens, credentials embedded in URLs
   (``oauth2:<secret>@`` / ``user:pass@``), ``Authorization`` / ``PRIVATE-TOKEN``
   header values and ``token=`` query parameters are masked even when the value
   was never registered.

A process-wide ``default_redactor`` is shared by errors, the git runner, the API
client, the audit layer and the logging filter, so a secret registered anywhere
is masked everywhere.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Iterable, Mapping
from typing import Any

from pydantic import SecretStr

REDACTED = "[REDACTED]"

# Registering very short values would mask ordinary text (and "" would corrupt
# every string), so such values are ignored.
_MIN_SECRET_LENGTH = 4

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # GitLab personal / project / group access tokens.
    (re.compile(r"glpat-[A-Za-z0-9_\-]+"), REDACTED),
    # Other GitLab token families (deploy, runner, feed, incoming-mail, ...).
    (
        re.compile(r"\bgl(?:dt|rt|rtr|ft|imt|agent|oas|cbt|soat|ffct|wt)-[A-Za-z0-9_\-]{8,}"),
        REDACTED,
    ),
    # oauth2:<secret>@ (with or without a scheme in front of it).
    (re.compile(r"(?i)\boauth2:[^@\s/]+@"), f"oauth2:{REDACTED}@"),
    # Any other credentials embedded in a URL: scheme://user[:pass]@host
    # (The scheme can only start where no scheme character precedes it: with a plain ``\b`` a
    # long run such as "a.a.a.a..." is rescanned from every dot, which is quadratic.)
    (re.compile(r"(?i)(?<![a-z0-9+.\-])([a-z][a-z0-9+.\-]*://)[^/\s@]+@"), rf"\1{REDACTED}@"),
    # Header values (also matches the quoted dict/JSON repr form).
    (
        re.compile(
            r"(?i)(?P<key>[\"']?(?:authorization|private-token|job-token|"
            r"x-gitlab-token|proxy-authorization)[\"']?\s*[:=]\s*[\"']?)"
            r"(?:(?:bearer|basic|token)\s+)?[^\s,;\"'}]+"
        ),
        rf"\g<key>{REDACTED}",
    ),
    # token=... / private_token=... / access_token=... in query strings.
    (re.compile(r"(?i)\b((?:private_|access_|refresh_)?token=)[^&\s\"']+"), rf"\1{REDACTED}"),
)


class Redactor:
    """Masks registered secret values and common token patterns."""

    def __init__(self) -> None:
        self._secrets: set[str] = set()
        self._lock = threading.Lock()

    def register(self, secret: str | SecretStr | None) -> None:
        """Start masking ``secret`` everywhere. Empty/very short values are ignored."""
        if secret is None:
            return
        value = secret.get_secret_value() if isinstance(secret, SecretStr) else secret
        if len(value) < _MIN_SECRET_LENGTH:
            return
        with self._lock:
            self._secrets.add(value)

    def clear(self) -> None:
        """Forget every registered secret (test isolation)."""
        with self._lock:
            self._secrets.clear()

    def redact(self, text: str) -> str:
        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)
        for secret in secrets:
            text = text.replace(secret, REDACTED)
        for pattern, replacement in _PATTERNS:
            text = pattern.sub(replacement, text)
        return text

    def redact_obj(self, value: Any) -> Any:
        """Recursively redact strings inside dicts, lists, tuples and sets."""
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, SecretStr):
            return REDACTED
        if isinstance(value, Mapping):
            return {self.redact(str(k)): self.redact_obj(v) for k, v in value.items()}
        if isinstance(value, (list, tuple, set, frozenset)):
            return [self.redact_obj(v) for v in value]
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return self.redact(str(value))


default_redactor = Redactor()


def redact(text: str) -> str:
    return default_redactor.redact(text)


def redact_obj(value: Any) -> Any:
    return default_redactor.redact_obj(value)


# Provider/API keys and secret-looking key=value pairs that the patterns above do not cover
# (used for untrusted text that is logged, stored or handed to a coding agent).
_KEY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # sk-..., sk-or-v1-..., sk-ant-...: OpenAI/OpenRouter/Anthropic-style keys.
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), REDACTED),
    # AWS access key ids, GitHub and Slack tokens, PEM private-key blocks.
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), REDACTED),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), REDACTED),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"), REDACTED),
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S
        ),
        REDACTED,
    ),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/\-]{16,}=*"), f"Bearer {REDACTED}"),
    # KEY=value / "apiKey": "value" where the key name says secret. The value must contain a
    # letter and a digit and must not be a call, so numeric usage fields ("input_tokens":
    # 1234567), prose ("token: expires after 15 minutes") and code (`const token =
    # localStorage.getItem("auth")`, `password = hash(raw)`) survive (BUG-01): generated keys and
    # passwords carry digits, code and prose rarely do in that position.
    # Linear time on long inputs: a match can only start at the beginning of an identifier
    # (the lookbehind), and the keyword is found by one lookahead over that identifier. The
    # obvious ``[\w\-]*keyword[\w\-]*`` form backtracks cubically on text such as
    # "tokentokentoken...", and logs are untrusted and up to 1 MB. The value is matched
    # possessively, so a value followed by "(" is rejected without trying shorter prefixes.
    (
        re.compile(
            r"(?i)(?P<key>[\"']?(?<![\w\-])"
            r"(?=[\w\-]*?(?:api[_\-]?key|token|secret|password|credential))[\w\-]+"
            r"[\"']?\s*[:=]\s*[\"']?)(?=[^\s\"',}();]*[A-Za-z])(?=[^\s\"',}();]*\d)"
            r"[^\s\"',}();]{6,}+(?!\()"
        ),
        rf"\g<key>{REDACTED}",
    ),
    # A password written as a phrase ("password: correct-horse-battery"): no digit is needed, but
    # the value must be a single word of at least 8 characters with a joining mark in it, so
    # prose ("password: expires soon") and calls (`password = hash(raw)`) survive.
    (
        re.compile(
            r"(?i)(?P<key>[\"']?(?<![\w\-])(?:pass(?:word|wd|phrase)|pwd)[\"']?\s*[:=]\s*[\"']?)"
            r"(?=[^\s\"',}();]*[A-Za-z])(?=[^\s\"',}();]*[\-_.!@#$%^&*])"
            r"[^\s\"',}();]{8,}+(?!\()"
        ),
        rf"\g<key>{REDACTED}",
    ),
)


def redact_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    """Mask ``secrets`` (exact values) plus every token/key pattern, in ``text``."""
    redactor = Redactor()
    for secret in secrets:
        redactor.register(secret)
    text = redactor.redact(text)
    for pattern, replacement in _KEY_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def scrub(text: str) -> str:
    """Mask every secret the process knows (registered token values, token patterns in
    ``default_redactor``) and every token- or key-shaped string (``_KEY_PATTERNS``)."""
    text = default_redactor.redact(text)
    for pattern, replacement in _KEY_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def scrub_obj(value: Any) -> Any:
    """``scrub`` for every string inside nested dicts, lists and tuples (other values as they
    are). What is stored in artefacts and the audit trail passes through this."""
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, SecretStr):
        return REDACTED
    if isinstance(value, Mapping):
        return {scrub(str(k)): scrub_obj(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [scrub_obj(v) for v in value]
    return value


class RedactingFilter(logging.Filter):
    """Logging filter that redacts the message, extra fields and tracebacks."""

    _STANDARD_ATTRS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
        "message",
        "asctime",
        "taskName",
    }

    def __init__(self, redactor: Redactor | None = None) -> None:
        super().__init__()
        self._redactor = redactor or default_redactor

    def filter(self, record: logging.LogRecord) -> bool:
        redactor = self._redactor
        try:
            message = record.getMessage()
        except Exception:  # malformed format args must not break logging
            message = str(record.msg)
        record.msg = redactor.redact(message)
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redactor.redact(record.exc_text)
        # Handlers append the cached (redacted) ``exc_text``; dropping the live
        # exception stops a custom formatter from re-rendering unredacted text.
        record.exc_info = None
        if record.stack_info:
            record.stack_info = redactor.redact(record.stack_info)
        for key, value in list(record.__dict__.items()):
            if key not in self._STANDARD_ATTRS:
                record.__dict__[key] = redactor.redact_obj(value)
        return True


def get_logger(name: str) -> logging.Logger:
    """Return a logger that redacts every record it emits.

    ``logging.Filter`` objects on a logger only see records created *on that
    logger*, not on its children, so every module logger must carry its own.
    """
    logger = logging.getLogger(name)
    if not any(isinstance(f, RedactingFilter) for f in logger.filters):
        logger.addFilter(RedactingFilter())
    return logger
