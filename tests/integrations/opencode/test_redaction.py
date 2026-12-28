from __future__ import annotations

from gtaf_factory.integrations.opencode.redaction import redact_text

SECRET = "sk-or-v1-0123456789abcdef0123456789abcdef"


def test_secrets_are_masked():
    for text in [
        f"key is {SECRET} done",
        "sk-ant-api03-abcdefghijklmnop1234567890",
        "Authorization: Bearer abcdefghijklmnop1234567890xyz",
        "using bearer abcdefghijklmnop1234567890xyz now",
        "OPENROUTER_API_KEY=hunter2hunter2",
        'export API_KEY="abcdef123456"',
        '{"apiKey": "abcdef123456", "other": 1}',
        "password: correct-horse-battery",
        "https://user:s3cretpass@example.com/repo.git",
        "glpat-" + "abcdefghij1234567890",  # assembled so the repo scan sees no token literal
    ]:
        out = redact_text(text)
        assert "[REDACTED]" in out
        for leaked in (
            "0123456789abcdef0123",
            "abcdefghijklmnop",
            "hunter2hunter2",
            "abcdef123456",
            "correct-horse",
            "s3cretpass",
            "abcdefghij1234567890",
        ):
            assert leaked not in out


def test_registered_exact_values_are_masked_wherever_they_appear() -> None:
    out = redact_text(
        "token was zzzzzzzz-custom-value in the middle", secrets=["zzzzzzzz-custom-value"]
    )
    assert "custom-value" not in out


def test_ordinary_text_and_usage_numbers_survive() -> None:
    text = (
        '{"type":"step_finish","part":{"tokens":{"total":13504,"input":11709},'
        '"input_tokens": 1234567, "cost":0}} Wrote file hello.txt successfully.'
    )
    assert redact_text(text) == text


def test_empty_and_short_secrets_are_ignored() -> None:
    assert redact_text("hello", secrets=["", "ab"]) == "hello"
