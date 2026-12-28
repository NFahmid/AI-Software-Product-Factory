"""TEST-ONLY scripted stand-ins for a misbehaving agent (injected as the modify step)."""

from __future__ import annotations

from pathlib import Path

from gtaf_factory.engineering.models import ControlledChangeRequest
from gtaf_factory.engineering.modifiers import Modifier, ModifierPlan


def scripted(code: str, *, paths: set[str] | None = None, additions: int | None = None) -> Modifier:
    """``python3 -c <code>`` as the modify step (``code`` must be a single line)."""
    assert "\n" not in code

    def modifier(request: ControlledChangeRequest, repo_path: Path) -> ModifierPlan:
        return ModifierPlan(
            argv=["python3", "-c", code],
            paths=frozenset(paths) if paths is not None else None,
            additions=additions,
        )

    return modifier


def argv_modifier(argv: list[str]) -> Modifier:
    def modifier(request: ControlledChangeRequest, repo_path: Path) -> ModifierPlan:
        return ModifierPlan(argv=list(argv))

    return modifier


APPEND_FAILING_TEST = scripted(
    "import pathlib;p=pathlib.Path('test_app.py');"
    "p.write_bytes(p.read_bytes() + bytes([10, 10]) + b'def test_always_fails():'"
    " + bytes([10]) + b'    assert False' + bytes([10]))",
    paths={"test_app.py"},
    additions=4,
)
