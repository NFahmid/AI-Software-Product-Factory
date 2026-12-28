"""Fencing untrusted text inside a prompt.

A Markdown code fence closes at the first line holding at least as many backticks as the opener.
A fixed three-backtick fence around untrusted text can therefore be closed by the text itself,
and whatever follows reads as part of the prompt. These helpers always open with more backticks
than the longest run inside the text, so nothing inside can close the block.
"""

from __future__ import annotations

import json
import re
from typing import Any

_BACKTICK_RUN = re.compile(r"`+")


def fence(text: str, info: str = "") -> str:
    """``text`` in a backtick fence no line of it can close; ``info`` is the language tag."""
    longest = max((len(run) for run in _BACKTICK_RUN.findall(text)), default=0)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}{info}\n{text}\n{ticks}"


def json_block(value: Any, *, indent: int | None = 2, ensure_ascii: bool = True) -> str:
    """``value`` as JSON in a ``json`` fence. ``json.dumps`` does not escape backticks, so the
    fence length still has to follow the content."""
    return fence(json.dumps(value, indent=indent, ensure_ascii=ensure_ascii), "json")


__all__ = ["fence", "json_block"]
