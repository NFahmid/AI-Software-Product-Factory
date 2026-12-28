"""Colour for the text the command-line scripts print.

One small, dependency-free helper so every script reads the same way:

* **green** for what passed or succeeded;
* **red** for what failed;
* **blue** for a suggestion: what to do next, how to fix it;
* **yellow** for a skipped step or a warning;
* **dim** for secondary detail.

Colour is only written to a real terminal. A pipe or a file gets plain text, so output that is
parsed or logged never carries escape codes. ``NO_COLOR`` (any value) turns it off,
``FORCE_COLOR`` turns it on, and ``TERM=dumb`` is respected. On Windows the terminal's escape
sequence mode is switched on first, and colour stays off if that is not possible.

The ``factory`` CLI draws with Rich and has its own theme (``gtaf_factory.cli.ui.theme``); this module is for
the plain ``print`` scripts: ``scripts/``, ``python -m gtaf_factory.policy_engine`` and ``engineering/``.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable
from typing import TextIO

RESET = "\x1b[0m"
#: Bright blue (94) reads better than plain blue (34) on the dark terminals most people use.
_CODES = {
    "pass": "32",
    "ok": "32",
    "fail": "31",
    "error": "31",
    "hint": "94",
    "info": "94",
    "warn": "33",
    "skip": "33",
    "muted": "2",
    "bold": "1",
}
KINDS = frozenset(_CODES)
_STATUS_KIND = {"PASS": "pass", "FAIL": "fail", "SKIP": "skip", "WARN": "warn", "OK": "pass"}

_windows_ready: bool | None = None


def _enable_windows_escape_codes() -> bool:
    """Switch the Windows console to escape-sequence mode (needed by older consoles)."""
    global _windows_ready
    if _windows_ready is not None:
        return _windows_ready
    if sys.platform != "win32":
        _windows_ready = True
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        ready = False
        for handle_id in (-11, -12):  # stdout, stderr
            handle = kernel32.GetStdHandle(handle_id)
            mode = ctypes.c_uint32()
            if handle in (0, -1) or not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                continue
            ready = bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004)) or ready
        _windows_ready = ready
    except Exception:  # noqa: BLE001 - colour is a nicety, never a failure
        _windows_ready = False
    return _windows_ready


def colour_enabled(stream: TextIO | None = None) -> bool:
    """Whether colour should be written to ``stream`` (default: standard output)."""
    if os.environ.get("NO_COLOR"):
        return False
    stream = stream if stream is not None else sys.stdout
    forced = bool(os.environ.get("FORCE_COLOR"))
    if not forced:
        if os.environ.get("TERM") == "dumb":
            return False
        isatty = getattr(stream, "isatty", None)
        if isatty is None or not isatty():
            return False
    return _enable_windows_escape_codes() or forced


def paint(text: str, kind: str, *, stream: TextIO | None = None) -> str:
    """``text`` in the colour of ``kind`` (``pass``, ``fail``, ``hint``, ``warn``, ``muted`` ...);
    unchanged when the stream is not a colour terminal."""
    code = _CODES.get(kind)
    if code is None or not text or not colour_enabled(stream):
        return text
    return f"\x1b[{code}m{text}{RESET}"


def badge(status: str, *, stream: TextIO | None = None) -> str:
    """``[PASS]`` / ``[FAIL]`` / ``[SKIP]`` / ``[WARN]`` painted by status (any text for others)."""
    return paint(f"[{status}]", _STATUS_KIND.get(status.upper(), "muted"), stream=stream)


def hint(text: str, *, stream: TextIO | None = None) -> str:
    """A suggestion line: ``fix: ...`` in blue."""
    return paint(text, "hint", stream=stream)


_WORDS = [
    (re.compile(r"\b(PASS|PASSED|OK|SUCCEEDED|SUCCESS)\b"), "pass"),
    (re.compile(r"\b(FAIL|FAILED|FAILURE|ERROR|INVALID|REFUSED|REJECTED|DENIED)\b"), "fail"),
    (re.compile(r"\b(WARN|WARNING|SKIP|SKIPPED|TIMED_OUT)\b"), "warn"),
]
_SUGGESTION_LINE = re.compile(r"^(\s*)(next|fix|hint|suggestion)\b(.*)$", re.IGNORECASE)


def _painter(kind: str, stream: TextIO | None) -> Callable[[re.Match[str]], str]:
    def paint_match(match: re.Match[str]) -> str:
        return paint(match.group(0), kind, stream=stream)

    return paint_match


def highlight(text: str, *, stream: TextIO | None = None) -> str:
    """Colour the status words (``PASS``, ``FAILED`` ...) and suggestion lines (``next ...``,
    ``fix: ...``) of a multi-line report. Only whole upper-case words are touched, so ordinary
    prose and values are left alone. Unchanged when the stream is not a colour terminal."""
    if not colour_enabled(stream):
        return text
    out = []
    for line in text.split("\n"):
        suggestion = _SUGGESTION_LINE.match(line)
        if suggestion:
            out.append(paint(line, "hint", stream=stream))
            continue
        for pattern, kind in _WORDS:
            line = pattern.sub(_painter(kind, stream), line)
        out.append(line)
    return "\n".join(out)


__all__ = ["KINDS", "badge", "colour_enabled", "highlight", "hint", "paint"]
