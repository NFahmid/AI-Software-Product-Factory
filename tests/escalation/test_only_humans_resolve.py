"""Nothing but the human-facing front-ends call ``resolve_intervention``: the orchestrator, the
graph nodes and the agents have no path to a human's decision (a structural check over the whole
code base). The front-ends are the API route and the CLI's one gate module (``cli/gates.py``),
which calls it only after a person chose the decision at a prompt (see tests/cli)."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKIP_DIRS = {".venv", "tests", "node_modules", ".git", "__pycache__", "build", "dist"}


def python_files() -> list[Path]:
    return [
        p
        for p in ROOT.rglob("*.py")
        if not (set(p.relative_to(ROOT).parts) & SKIP_DIRS) and "migrations" not in p.parts
    ]


def callers_of(name: str) -> set[str]:
    found: set[str] = set()
    for path in python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if called == name:
                    found.add(path.relative_to(ROOT).as_posix())
    return found


def test_only_the_human_front_ends_call_resolve_intervention() -> None:
    # plus full automation, which calls it only through its own explicit door (actor_type
    # "automation" with a verified authority; tests/automation/test_only_automation_decides.py)
    assert callers_of("resolve_intervention") == {
        "gtaf_factory/api/routes/workflows.py",
        "gtaf_factory/cli/gates.py",
        "gtaf_factory/automation/decider.py",
    }


def test_only_the_workflow_service_records_a_resolution_approval() -> None:
    uses = set()
    for path in python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "INTERVENTION_RESOLUTION":
                uses.add(path.relative_to(ROOT).as_posix())
    # the service that records it, the guard that checks it, and the ClickUp task text, which only
    # uses it as a key for a read-only display label
    assert uses == {
        "gtaf_factory/orchestrator/workflows/service.py",
        "gtaf_factory/orchestrator/state_machine/intervention.py",
        "gtaf_factory/integrations/clickup/render.py",
    }


def test_the_route_takes_its_identity_from_the_human_actor_dependency() -> None:
    source = (ROOT / "gtaf_factory" / "api/routes/workflows.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    (route,) = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "resolve_intervention"
    ]
    # get_human_decider is get_human_actor_id plus the refusal of system identities
    assert "get_human_decider" in ast.unparse(route.args)
    # ... and nothing in its request model can carry an identity
    from gtaf_factory.api.schemas.workflow import ResolveInterventionRequest

    assert set(ResolveInterventionRequest.model_fields) == {
        "decision",
        "additional_iterations",
        "comment",
    }
