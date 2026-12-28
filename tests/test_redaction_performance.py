"""Redaction runs over untrusted logs of up to 1 MB, so it must be linear on hostile input.

These patterns once took minutes on a few thousand characters ("tokentoken..." and "a.a.a...").
The bound is generous (CI machines are slow); the old behaviour missed it by orders of magnitude.
"""

from __future__ import annotations

import time

from gtaf_factory.factory_common.redaction import REDACTED, default_redactor, redact_secrets

SIZE = 200_000
LIMIT_SECONDS = 5.0

HOSTILE = {
    "repeated keyword": "token" * (SIZE // 5),
    "one long identifier": "x" * SIZE,
    "dashes inside a word": "a-" * (SIZE // 2),
    "dotted run": "a." * (SIZE // 2),
    "keyword and equals": "key=" * (SIZE // 4),
    "colons": "a:" * (SIZE // 2),
    "long value": "password=" + "a" * SIZE,
    "long key prefix": "sk-" + "a" * SIZE,
    "long bearer": "bearer " + "a" * SIZE,
}


def test_redaction_is_fast_on_hostile_input():
    for name in HOSTILE:
        text = HOSTILE[name]
        started = time.perf_counter()
        default_redactor.redact(text)
        redact_secrets(text)
        assert time.perf_counter() - started < LIMIT_SECONDS


def test_secrets_are_still_masked():
    for text, secret in [
        ("OPENROUTER_API_KEY=abcdef123456", "abcdef123456"),
        ('{"apiKey": "abcdef123456"}', "abcdef123456"),
        ("my-secret-token: s3cr3tvalue", "s3cr3tvalue"),
        ("x.password=hunter2hunter2", "hunter2hunter2"),
        ("see https://user:pass1234@example.com/repo.git", "pass1234"),
        ("pip install -i http://u:tok3n99@pypi.example/simple x", "tok3n99"),
        ("sk-or-v1-abcdefghijklmnop1234", "abcdefghijklmnop1234"),
    ]:
        masked = redact_secrets(default_redactor.redact(text))
        assert secret not in masked and REDACTED in masked


def test_ordinary_text_is_left_alone():
    for text in [
        '"input_tokens": 1234567',
        "tokens used: 4096",
        "the password field is required",
        "a.b.c",
    ]:
        assert redact_secrets(default_redactor.redact(text)) == text
