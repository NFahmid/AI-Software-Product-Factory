"""Architecture guard: OpenCode stays behind the CodingHarness abstraction (NFR-03, 9.5)."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = "gtaf_factory.integrations.opencode"
SKIP_DIRS = {"tests", ".venv", ".venv_fresh", "venv", "node_modules", "__pycache__", ".git"}

# The only modules outside integrations/opencode/ that may import it.
ALLOWLIST = {"gtaf_factory/agents/engineer/factory.py"}


def _sources() -> list[Path]:
    return sorted(
        p
        for p in ROOT.rglob("*.py")
        if not SKIP_DIRS.intersection(p.relative_to(ROOT).parts[:-1])
        and not p.relative_to(ROOT).parts[0].endswith(".egg-info")
    )


def _imported_modules(path: Path) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            modules.add(base)
            # "from gtaf_factory.integrations import opencode" imports the package too.
            modules.update(f"{base}.{alias.name}" for alias in node.names)
    return modules


def _touches_opencode(modules: set[str]) -> bool:
    return any(m == PACKAGE or m.startswith(PACKAGE + ".") for m in modules)


def test_only_allowlisted_modules_import_opencode() -> None:
    offenders = []
    for path in _sources():
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith("gtaf_factory/integrations/opencode/") or rel in ALLOWLIST:
            continue
        if _touches_opencode(_imported_modules(path)):
            offenders.append(rel)
    assert not offenders, f"these modules must not import {PACKAGE}: {offenders}"


def test_allowlist_entries_exist_and_are_needed() -> None:
    for rel in ALLOWLIST:
        path = ROOT / rel
        assert path.is_file(), f"stale allowlist entry {rel}"
        assert _touches_opencode(_imported_modules(path)), f"{rel} no longer needs allowlisting"


def test_engineer_package_imports_no_integration_except_in_factory() -> None:
    for path in sorted((ROOT / "gtaf_factory" / "agents" / "engineer").rglob("*.py")):
        if path.name == "factory.py":
            continue
        integrations = {
            m
            for m in _imported_modules(path)
            if m.removeprefix("gtaf_factory.").split(".")[0] == "integrations"
        }
        assert not integrations, f"{path.name} imports {sorted(integrations)}"


def test_engineer_agent_layer_is_free_of_orchestrator_and_database_imports() -> None:
    """The agent layer stays pure: persistence and orchestration are injected, not imported."""
    for path in sorted((ROOT / "gtaf_factory" / "agents" / "engineer").rglob("*.py")):
        if path.name == "factory.py":  # reads the application settings, like integrations/llm
            continue
        forbidden = {
            m
            for m in _imported_modules(path)
            if m.removeprefix("gtaf_factory.").split(".")[0]
            in {"orchestrator", "database", "sqlalchemy", "api"}
        }
        assert not forbidden, f"{path.relative_to(ROOT)} imports {sorted(forbidden)}"


def test_scanner_detects_all_import_forms(tmp_path: Path) -> None:
    for source in (
        "import gtaf_factory.integrations.opencode",
        "from gtaf_factory.integrations.opencode import OpenCodeHarness",
        "from gtaf_factory.integrations.opencode.harness import OpenCodeHarness",
        "from gtaf_factory.integrations import opencode",
        "def f():\n    from gtaf_factory.integrations.opencode import OpenCodeHarness",
    ):
        module = tmp_path / "m.py"
        module.write_text(source, encoding="utf-8")
        assert _touches_opencode(_imported_modules(module)), source
    module.write_text("from gtaf_factory.integrations.gitlab import service", encoding="utf-8")
    assert not _touches_opencode(_imported_modules(module))
