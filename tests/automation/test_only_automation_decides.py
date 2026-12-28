"""Structure: the automatic-decision door is used by full automation and by nothing else.

The CLI keeps its own rule (``tests/cli/test_no_auto_approval.py``: no CLI code decides a gate
without a person). This adds: outside ``gtaf_factory/automation`` no shipped code asks a service to
decide with ``actor_type="automation"``, and the only ``GateDecider`` that is not a person lives in
``gtaf_factory/automation/decider.py``.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "gtaf_factory"


def _automation_door_calls() -> set[str]:
    found: set[str] = set()
    for path in PACKAGE.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            for keyword in node.keywords:
                if keyword.arg != "actor_type":
                    continue
                value = keyword.value
                if (isinstance(value, ast.Constant) and value.value == "automation") or (
                    isinstance(value, ast.Name) and value.id == "AUTOMATION_ACTOR_TYPE"
                ):
                    found.add(path.relative_to(ROOT).as_posix())
    return found


def test_only_full_automation_uses_the_automatic_decision_door() -> None:
    callers = _automation_door_calls()
    assert callers, "expected the automation decider to use the door"
    assert all(c.startswith("gtaf_factory/automation/") for c in callers), callers


def test_no_cli_module_defines_a_decider_that_approves_by_itself() -> None:
    cli = PACKAGE / "cli"
    for path in cli.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name.endswith("Decider"):
                assert path.name == "deciders.py" and node.name in {"CliDecider", "GateDecider"}, (
                    f"{path}: {node.name}"
                )
