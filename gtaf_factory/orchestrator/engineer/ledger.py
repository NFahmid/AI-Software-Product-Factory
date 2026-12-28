"""The Engineer's change ledger (``.git/ai-factory/ledger.json``, WS3).

The Engineer says why each file changed, which behaviour changed and what each new test is for
(``intent``: ``new_behaviour`` must fail on the old code, ``preserved_behaviour`` must pass on it).
It is read after the coding run and stored on the engineering run: the CI checks compare it with
the diff (a file it does not explain) and with the tests' results on the base commit. A missing or
malformed ledger is recorded as such, never a reason to fail the run.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

LEDGER_RELATIVE = Path(".git") / "ai-factory" / "ledger.json"
MAX_LEDGER_BYTES = 64_000
MAX_ENTRIES = 200
_INTENTS = frozenset({"new_behaviour", "preserved_behaviour"})


def _strings(entry: Any, keys: tuple[str, ...]) -> dict[str, str]:
    if not isinstance(entry, dict):
        return {}
    return {k: str(entry[k])[:300] for k in keys if isinstance(entry.get(k), (str, int, float))}


def read_ledger(workspace: Path) -> dict[str, Any]:
    """The ledger the Engineer wrote, cleaned to its known shape, with ``status``."""
    path = workspace / LEDGER_RELATIVE
    if not path.is_file():
        return {"status": "missing"}
    try:
        if path.stat().st_size > MAX_LEDGER_BYTES:
            return {"status": "too_large"}
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"status": "malformed"}
    if not isinstance(raw, dict):
        return {"status": "malformed"}
    files = [_strings(f, ("path", "reason")) for f in raw.get("files") or []][:MAX_ENTRIES]
    changes = [
        _strings(c, ("target", "before", "after")) for c in raw.get("behaviour_changes") or []
    ][:MAX_ENTRIES]
    tests = []
    for t in (raw.get("tests") or [])[:MAX_ENTRIES]:
        entry = _strings(t, ("file", "name", "intent", "criterion"))
        if entry.get("intent") not in _INTENTS:
            entry.pop("intent", None)
        if entry:
            tests.append(entry)
    checklist = [
        _strings(c, ("id", "evidence", "test", "gap")) for c in raw.get("checklist") or []
    ][:MAX_ENTRIES]
    return {
        "status": "ok",
        "files": [f for f in files if f.get("path")],
        "behaviour_changes": [c for c in changes if c],
        "tests": tests,
        "checklist": [c for c in checklist if c.get("id")],
    }


def unexplained_files(ledger: dict[str, Any], changed: list[str]) -> list[str]:
    """Changed files the ledger gives no reason for (empty when there is no usable ledger)."""
    if ledger.get("status") != "ok":
        return []
    explained = {f.get("path") for f in ledger.get("files") or []}
    return sorted(p for p in changed if p not in explained)


def checklist_problems(ledger: dict[str, Any], workspace: Path) -> list[tuple[str, str]]:
    """``(row id, problem)`` for each checklist row the Engineer filled in badly (empty when there
    is no usable ledger or no checklist).

    A row is bad when it has neither evidence nor a stated gap, or its evidence (``path:line``)
    names a file that is not in the checkout or a line past the end of it.
    """
    if ledger.get("status") != "ok":
        return []
    problems = []
    for row in ledger.get("checklist") or []:
        rid = row.get("id", "?")
        evidence = (row.get("evidence") or "").strip()
        if not evidence:
            if not (row.get("gap") or "").strip():
                problems.append((rid, "has neither evidence nor a stated gap"))
            continue
        path, _, line = evidence.partition(":")
        target = (workspace / path.strip()).resolve()
        try:
            target.relative_to(workspace.resolve())
        except ValueError:
            problems.append((rid, f"evidence '{evidence}' is outside the repository"))
            continue
        if not target.is_file():
            problems.append((rid, f"evidence '{evidence}' names a file that does not exist"))
            continue
        digits = line.split("-")[0].strip()
        if digits.isdigit():
            try:
                count = len(target.read_text(encoding="utf-8", errors="replace").splitlines())
            except OSError:
                continue
            if int(digits) > count:
                problems.append(
                    (rid, f"evidence '{evidence}' is past the end of the file ({count} lines)")
                )
    return problems
