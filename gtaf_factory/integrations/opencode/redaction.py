"""Masks API keys and tokens in OpenCode output before it is logged or stored.

The implementation is shared (``gtaf_factory.factory_common.redaction.redact_secrets``): GitLab
tokens, URL credentials and auth headers, plus ``sk-...`` provider keys, bare bearer
tokens and ``*_API_KEY=value`` pairs, and any exact secret values passed in.
"""

from __future__ import annotations

from collections.abc import Iterable

from gtaf_factory.factory_common.redaction import redact_secrets


def redact_text(text: str, secrets: Iterable[str] = ()) -> str:
    """Return ``text`` with registered ``secrets`` and key/token-looking values masked."""
    return redact_secrets(text, secrets)
