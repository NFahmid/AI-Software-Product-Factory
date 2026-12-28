"""The scripted stand-in for the coding agent: one single-line argv per built-in change.

The OpenCode harness replaces this step in real runs. The policy engine rejects any
argument containing a newline or NUL, so the code is built with ``repr()`` and
every newline appears as the two characters ``\\n`` inside a string literal.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from gtaf_factory.engineering.models import ControlledChangeRequest

APPENDED_TEST_NAME = "test_missed_sessions_empty_schedule"
APPENDED_TEST = (
    "\n\n"
    f"def {APPENDED_TEST_NAME}():\n"
    "    assert ReadingSchedule().missed_sessions(today=date(2026, 10, 10)) == []\n"
)


@dataclass(frozen=True)
class ModifierPlan:
    """What the step will run and what the host expects to see afterwards.

    ``paths`` / ``additions`` / ``deletions`` are ``None`` when the host cannot predict
    them (an arbitrary scripted change); the host-side path check still applies.
    """

    argv: list[str]
    paths: frozenset[str] | None = None
    additions: int | None = None
    deletions: int | None = None
    new_test_name: str | None = None


Modifier = Callable[[ControlledChangeRequest, Path], ModifierPlan]


def _appended_text(request: ControlledChangeRequest) -> str:
    if request.change.mode == "append_test":
        return APPENDED_TEST
    return f"# ai-factory smoke {request.run_id}\n"


def build_modify_command(text: str, target_file: str) -> list[str]:
    """``python3 -c <one line>`` appending ``text`` to ``target_file``.

    Works on bytes so existing content (including CRLF line endings) is never
    rewritten: only the appended lines show up in the diff, in the file's own
    line-ending style.
    """
    code = (
        "import pathlib;"
        f"p=pathlib.Path({target_file!r});"
        "b=p.read_bytes() if p.exists() else b'';"
        "e=b'\\r\\n' if b'\\r\\n' in b else b'\\n';"
        "b=b+e if b and not b.endswith(b'\\n') else b;"
        f"t={text!r}.replace('\\n',e.decode()).encode();"
        "p.write_bytes(b+t)"
    )
    if any(ch in code for ch in "\n\r\x00"):
        raise ValueError("the modify command must be a single line")
    return ["python3", "-c", code]


def builtin_modifier(request: ControlledChangeRequest, repo_path: Path) -> ModifierPlan:
    text = _appended_text(request)
    target = request.change.target_file
    existing = repo_path / target
    deletions = 0
    if existing.is_file():
        data = existing.read_bytes()
        # A missing final newline makes git count the old last line as changed.
        deletions = 1 if data and not data.endswith(b"\n") else 0
    additions = text.count("\n") + deletions
    return ModifierPlan(
        argv=build_modify_command(text, target),
        paths=frozenset({target}),
        additions=additions,
        deletions=deletions,
        new_test_name=APPENDED_TEST_NAME if request.change.mode == "append_test" else None,
    )
