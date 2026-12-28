"""Independence guard: the engine is pure, persistence is opt-in, and nothing imports the graph.

``run_validation`` (and ``import validation_engine``) must not need the orchestrator or LangGraph.
The recording and retrieval modules need the artefact store, the audit service and the
validation layer, which live under ``orchestrator/``; they may import those three data-layer
packages and nothing else from there (never the graph, the state machine or any LangGraph code).
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "gtaf_factory" / "validation_engine"

PERSISTENCE_MODULES = {"recording.py", "review.py"}
ALLOWED_ORCHESTRATOR = (
    "gtaf_factory.orchestrator.artefacts",
    "gtaf_factory.orchestrator.audit",
    "gtaf_factory.orchestrator.validation",
)


def imported_modules(path: Path) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def loaded_after_import(statement: str) -> set[str]:
    code = f"import sys; {statement}; print('\\n'.join(sorted(sys.modules)))"
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT, check=True
    )
    return set(done.stdout.split())


def test_no_module_imports_langgraph():
    for path in PACKAGE.glob("*.py"):
        bad = {
            m
            for m in imported_modules(path)
            if m.removeprefix("gtaf_factory.").split(".")[0] == "langgraph"
        }
        assert not bad, f"{path.name} imports {bad}"


def test_only_the_persistence_modules_touch_the_orchestrator_and_only_its_data_layer():
    for path in PACKAGE.glob("*.py"):
        orchestrator = {
            m
            for m in imported_modules(path)
            if m.removeprefix("gtaf_factory.").split(".")[0] == "orchestrator"
        }
        if path.name not in PERSISTENCE_MODULES:
            assert not orchestrator, f"{path.name} must not import the orchestrator: {orchestrator}"
        else:
            bad = {m for m in orchestrator if not m.startswith(ALLOWED_ORCHESTRATOR)}
            assert not bad, f"{path.name} imports outside the data layer: {bad}"


def test_the_pure_engine_does_not_import_persistence():
    for name in (
        "config.py",
        "loader.py",
        "models.py",
        "runner.py",
        "errors.py",
        "gate.py",
        "__init__.py",
    ):
        imports = imported_modules(PACKAGE / name)
        assert not {m for m in imports if m.startswith("gtaf_factory.validation_engine.re")}, name
        assert not {m for m in imports if m.startswith("sqlalchemy")}, name


def test_importing_the_engine_loads_no_orchestrator_langgraph_or_persistence_code():
    loaded = loaded_after_import("import gtaf_factory.validation_engine")
    assert not {
        m
        for m in loaded
        if m.removeprefix("gtaf_factory.").split(".")[0] in {"orchestrator", "langgraph"}
    }
    assert (
        "gtaf_factory.validation_engine.recording" not in loaded
        and "gtaf_factory.validation_engine.review" not in loaded
    )


def test_recording_and_review_load_no_langgraph_or_graph_code():
    loaded = loaded_after_import(
        "import gtaf_factory.validation_engine.recording, gtaf_factory.validation_engine.review"
    )
    assert not {m for m in loaded if m.removeprefix("gtaf_factory.").split(".")[0] == "langgraph"}
    assert not {
        m
        for m in loaded
        if m.startswith(
            ("gtaf_factory.orchestrator.graph", "gtaf_factory.orchestrator.state_machine")
        )
    }
