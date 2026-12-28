"""Exception handling rules for shipped code.

* no bare ``except:``;
* a handler for ``Exception`` / ``BaseException`` whose whole body is ``pass`` must carry a comment
  that says why swallowing is right (an observer that must not change an outcome, an expected
  "not found" probe, ...): a silent swallow with no reason is how failures get lost.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = (
    "agents", "api", "database", "engineering", "factory_common", "integrations", "orchestrator",
    "policy_engine", "prompts", "sandbox", "schemas", "scripts", "validation_engine",
)  # fmt: skip


def handlers() -> list[tuple[Path, ast.ExceptHandler, list[str]]]:
    found = []
    for package in PACKAGES:
        for path in (ROOT / "gtaf_factory" / package).rglob("*.py"):
            if "migrations" in path.parts:
                continue
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source)
            lines = source.splitlines()
            found += [(path, n, lines) for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler)]
    return found


def test_there_is_no_bare_except() -> None:
    bare = [f"{p.relative_to(ROOT)}:{n.lineno}" for p, n, _ in handlers() if n.type is None]
    assert bare == []


def test_a_handler_that_only_passes_says_why() -> None:
    unexplained = []
    for path, node, lines in handlers():
        broad = node.type is not None and ast.unparse(node.type) in ("Exception", "BaseException")
        only_pass = all(isinstance(b, ast.Pass) for b in node.body)
        if not (broad and only_pass):
            continue
        span = lines[node.lineno - 1 : node.end_lineno]  # the except line and its body
        if not any("#" in line for line in span):
            unexplained.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert unexplained == []
