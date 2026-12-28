"""No CLI code path decides a human gate without a person choosing it.

Three kinds of evidence:

* structure: the service methods that record a decision are called from one function in one
  module, and that function is reached only from a branch that tests the person's menu choice;
* surface: the command line has no flag and the environment no variable that could approve;
* behaviour: tests/cli/test_flows.py drives each prompt of the gate to end-of-input and shows
  nothing is recorded (``test_end_of_input_at_a_prompt_never_decides``).
"""

from __future__ import annotations

import ast
from pathlib import Path

import typer.main

from gtaf_factory.cli.app import app

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "gtaf_factory" / "cli"

DECIDING = {
    "approve_product",
    "reject_product",
    "request_product_revision",
    "approve_design",
    "reject_design",
    "request_design_revision",
    "cancel_workflow",
    "resolve_intervention",
}
ALLOWED_ENV = {
    "FACTORY_ACTOR_ID",
    "FACTORY_TIMEZONE",
    "FACTORY_CONFIG_DIR",
    # lowers the Docker-memory readiness threshold of ``factory setup`` on a small server; it
    # decides nothing about a workflow
    "FACTORY_MIN_DOCKER_MEMORY_GIB",
}


def parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def called_name(node: ast.Call) -> str:
    func = node.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def enclosing_function(tree: ast.Module, target: ast.AST) -> str | None:
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef) and any(n is target for n in ast.walk(fn)):
            # the innermost function wins
            inner = [
                f
                for f in ast.walk(fn)
                if isinstance(f, ast.FunctionDef)
                and f is not fn
                and any(n is target for n in ast.walk(f))
            ]
            return inner[0].name if inner else fn.name
    return None


def test_only_cli_gates_calls_the_deciding_service_methods_and_only_from_apply() -> None:
    callers: dict[str, set[str | None]] = {}
    for path in CLI.rglob("*.py"):
        tree = parse(path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and called_name(node) in DECIDING:
                callers.setdefault(path.relative_to(ROOT).as_posix(), set()).add(
                    enclosing_function(tree, node)
                )
    assert set(callers) == {"gtaf_factory/cli/gates.py"}
    assert callers["gtaf_factory/cli/gates.py"] <= {"_apply", "_apply_resolution"}


def test_a_decision_is_only_recorded_from_a_branch_that_tests_the_menu_choice() -> None:
    """Every call that records a decision sits under ``if choice == ...`` (the person's answer)."""
    tree = parse(CLI / "gates.py")
    recorders = {"_record", "_record_resolution"}
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and called_name(n) in recorders]
    assert calls, "expected the gates to record decisions"
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    for call in calls:
        node: ast.AST = call
        guarded = False
        while node in parents:
            node = parents[node]
            if isinstance(node, ast.If) and "choice" in ast.unparse(node.test):
                guarded = True
                break
        assert guarded, f"line {call.lineno}: a decision is recorded outside a choice branch"


def test_the_gate_choice_comes_only_from_the_prompter() -> None:
    """``choice`` is assigned from ``ctx.prompter.select`` and nowhere else in the gate module."""
    tree = parse(CLI / "gates.py")
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "choice" for t in node.targets
        ):
            assert "prompter.select" in ast.unparse(node.value), ast.unparse(node)


def test_the_command_line_has_no_flag_that_could_decide() -> None:
    command = typer.main.get_command(app)
    names: set[str] = set()

    def collect(cmd) -> None:  # type: ignore[no-untyped-def]
        for param in cmd.params:
            names.update(param.opts)
            names.add(param.name or "")
        for sub in getattr(cmd, "commands", {}).values():
            collect(sub)

    collect(command)
    flags = {n.lstrip("-").lower() for n in names}
    forbidden = {"yes", "y", "approve", "auto-approve", "auto", "force", "no-confirm", "assume-yes"}
    assert not flags & forbidden, flags & forbidden


def test_the_only_environment_variables_are_about_identity_zone_and_config() -> None:
    found: set[str] = set()
    for path in CLI.rglob("*.py"):
        for node in ast.walk(parse(path)):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value.startswith("FACTORY_") and node.value.isupper():
                    found.add(node.value)
    assert found <= ALLOWED_ENV, found - ALLOWED_ENV


def test_no_prompt_in_the_gates_has_a_yes_default_for_a_decision() -> None:
    """Confirmations in the gate module never pass ``default=True``."""
    tree = parse(CLI / "gates.py")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and called_name(node) == "confirm":
            for keyword in node.keywords:
                assert not (
                    keyword.arg == "default"
                    and isinstance(keyword.value, ast.Constant)
                    and keyword.value.value is True
                )
