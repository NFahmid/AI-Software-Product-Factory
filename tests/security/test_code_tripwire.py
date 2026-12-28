"""Code tripwire: shipped code must contain no merge/approve/deploy/CI-variable capability.

An AST scan over every shipped package (tests excluded). Legitimate occurrences
(the deny-list strings that *define* the restrictions) are allowlisted one by one.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Every top-level folder that holds shipped Python is scanned, found rather than listed, so a new
# package cannot slip past the scan by not being added to a list. Only what is not
# shipped code is skipped: tests, docs, run output, and the git-ignored local folders (the factory's
# clones of target repositories and packaging output), which hold other projects' code.
NOT_SHIPPED = {
    "tests",
    "docs",
    "reports",
    "node_modules",
    "venv",
    "local_copies",
    "build",
    "dist",
}


def _discover() -> list[str]:
    return sorted(
        p.name
        for p in ROOT.iterdir()
        if p.is_dir()
        and not p.name.startswith(".")
        and not p.name.endswith(".egg-info")
        and p.name not in NOT_SHIPPED
        and any(p.rglob("*.py"))
    )


SCANNED = _discover()

FORBIDDEN_CALLS = {"merge", "approve", "unapprove", "accept"}
FORBIDDEN_ATTRIBUTES = {"variables", "deployments", "environments", "deploy_tokens", "deploy_keys"}
PROTECTED_BRANCH_WRITES = {"create", "delete", "update", "save"}
FORBIDDEN_STRINGS = {
    # Whole path segments only: "/merge_requests" and the human "/approve-product"
    # route are not merge/approve API calls.
    "/merge": re.compile(r"/merge(?![\w-])"),
    "/approve": re.compile(r"/approve(?![\w-])"),
    "merge_when_pipeline_succeeds": re.compile(r"merge_when_pipeline_succeeds"),
    "force_push": re.compile(r"(?<!allow_)force_push"),
    "allow_force_push": re.compile(r"allow_force_push"),
}

# (relative path, token): the definitions of the restrictions themselves.
ALLOWLIST = {
    # FORBIDDEN_ACTIONS names the action that is always denied.
    ("gtaf_factory/policy_engine/invariants.py", "force_push"),
    # FORBIDDEN_YAML_KEYS names keys a policy file may never contain.
    ("gtaf_factory/policy_engine/invariants.py", "allow_force_push"),
    ("gtaf_factory/policy_engine/invariants.py", "merge_when_pipeline_succeeds"),
}


def _sources() -> list[Path]:
    files: list[Path] = []
    for package in SCANNED:
        files.extend(p for p in (ROOT / package).rglob("*.py") if "tests" not in p.parts)
    return sorted(files)


def _chain(node: ast.AST) -> list[str]:
    names: list[str] = []
    while True:
        if isinstance(node, ast.Attribute):
            names.append(node.attr)
            node = node.value
        elif isinstance(node, (ast.Call, ast.Subscript)):
            node = node.func if isinstance(node, ast.Call) else node.value
        else:
            return names


def _docstring_nodes(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                ids.add(id(body[0].value))
    return ids


def scan(path: Path) -> list[tuple[str, int, str]]:
    rel = path.relative_to(ROOT).as_posix()
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
    docstrings = _docstring_nodes(tree)
    hits: list[tuple[str, int, str]] = []
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in FORBIDDEN_CALLS:
                hits.append((rel, line, f"call .{node.func.attr}()"))
        if isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_ATTRIBUTES:
                hits.append((rel, line, f"attribute .{node.attr}"))
            if node.attr in PROTECTED_BRANCH_WRITES and "protectedbranches" in _chain(node.value):
                hits.append((rel, line, f"protectedbranches.{node.attr}"))
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
        ):
            for token, pattern in FORBIDDEN_STRINGS.items():
                if pattern.search(node.value) and (rel, token) not in ALLOWLIST:
                    hits.append((rel, line, f"string {token!r}"))
    return hits


def test_no_forbidden_capability_in_source():
    """One scan over every shipped source file (it used to be one test id per file)."""
    sources = _sources()
    assert sources, "no source files found to scan"
    assert [hit for path in sources for hit in scan(path)] == []


def test_tripwire_detects_violations(tmp_path):
    bad = ROOT / "gtaf_factory" / "policy_engine" / "_tripwire_probe_tmp.py"
    bad.write_text(
        "def f(project, mr):\n"
        "    mr.merge()\n"
        "    mr.approve()\n"
        "    project.variables.list()\n"
        "    project.protectedbranches.create({'name': 'x'})\n"
        "    project.protectedbranches.get('main').save()\n"
        "    project.protectedbranches.list()\n"
        "    return {'merge_when_pipeline_succeeds': True, 'u': '/merge',\n"
        "            'ok': '/merge_requests', 'human': '/approve-product'}\n",
        encoding="utf-8",
    )
    try:
        found = {hit[2] for hit in scan(bad)}
    finally:
        bad.unlink()
    assert found == {
        "call .merge()",
        "call .approve()",
        "attribute .variables",
        "protectedbranches.create",
        "protectedbranches.save",
        "string 'merge_when_pipeline_succeeds'",
        "string '/merge'",
    }


def test_allowlist_entries_are_still_needed():
    """Every allowlisted token must still occur, so stale entries cannot hide new ones."""
    for rel, token in ALLOWLIST:
        assert FORBIDDEN_STRINGS[token].search((ROOT / rel).read_text(encoding="utf-8")), (
            rel,
            token,
        )
