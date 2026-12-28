"""Route access check for a FastAPI service: who may call each route, before and after the change.

The Django access probe (``access_probe.py``) sends requests as each role in the sandbox. FastAPI
has no user model to read roles from, so this check reads the same facts from the source
(``gtaf_factory.agents.repo_profile.fastapi_facts``: each route, its path and the ``Depends`` / ``Security``
dependencies of the route, its router and its ``include_router`` call) on the change and on the base
commit, and reports the same three things with the same rule ids:

* ``AP-01`` a route that required a user, token or scope on the base code is now public;
* ``AP-02`` a route that was public is now protected (is that meant?);
* ``AP-03`` a route that changes data and has no authentication dependency: "new" when the change
  added it, "still" when the base had it too.

It is a reading of the code, not a call: a route protected by middleware or by a check inside its
body shows as public. The findings say so. The mode is the ``access_probe`` gate in
``policies/quality_gates.yaml`` (the same switch as the Django probe).
"""

from __future__ import annotations

import shutil
import tempfile
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtaf_factory.agents.repo_profile.fastapi_facts import fastapi_facts, is_fastapi
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.schemas.ci_result import CheckKind, CheckStatus, CiFailureCategory
from gtaf_factory.validation_engine.checks.access_probe import (
    MAX_FINDINGS,
    MAX_OPEN,
    RULE_CLOSED,
    RULE_OPEN,
    RULE_OPENED,
    _finding,
    write_base_tree,
)
from gtaf_factory.validation_engine.checks.diff_hygiene import Finding
from gtaf_factory.validation_engine.checks.gates import GateMode, load_gate_mode
from gtaf_factory.validation_engine.models import CheckResult

logger = get_logger(__name__)

CHECK_NAME = "access-routes"
COMMAND = "factory: who may call each FastAPI route, on the change and on the base code"
MUTATING = ("POST", "PUT", "PATCH", "DELETE")
MAX_FILES = 3000
_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "build", "dist"}


def python_files(root: Path) -> list[str]:
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        if any(part in _SKIP_DIRS for part in relative.parts):
            continue
        found.append(relative.as_posix())
        if len(found) >= MAX_FILES:
            break
    return found


def route_access(root: Path) -> dict[str, str] | None:
    """``{"GET /items": "requires get_current_user"}``; ``None`` when this is no FastAPI project."""
    names = python_files(root)
    if not is_fastapi(root, names):
        return None
    return {e.name: e.access for e in fastapi_facts(root, names).entry_points}


def _protected(access: str) -> bool:
    return access.startswith("requires")


def findings_for(
    before: dict[str, str] | None, after: dict[str, str], *, blocking: bool
) -> list[Finding]:
    findings: list[Finding] = []
    public_data: list[tuple[str, bool]] = []
    for route, access in sorted(after.items()):
        old = None if before is None else before.get(route)
        if old is not None and _protected(old) and not _protected(access):
            findings.append(
                _finding(
                    RULE_OPENED,
                    route,
                    f"was `{old}` on the base code and is now `{access}`. If the story did not "
                    "ask for this, the change opened the route (read from the code, not called).",
                    "restore the dependency, or say in the story who may call it",
                    blocking,
                )
            )
        elif old is not None and not _protected(old) and _protected(access):
            findings.append(
                _finding(
                    RULE_CLOSED,
                    route,
                    f"was `{old}` on the base code and is now `{access}`. Check that no screen "
                    "or flow that called it without signing in depended on it.",
                    "let the callers that use it reach it, or change the screens that call it",
                    blocking,
                )
            )
        if route.split(" ", 1)[0] in MUTATING and not _protected(access):
            public_data.append((route, old is None))
    public_data.sort(key=lambda row: (not row[1], row[0]))
    for route, is_new in public_data[:MAX_OPEN]:
        kind = "added by this change" if is_new else "still"
        findings.append(
            _finding(
                RULE_OPEN,
                route,
                f"changes data and has no authentication dependency ({kind} open to anyone). "
                "Authentication done by middleware or inside the function is not seen here.",
                "add a Depends(...) that requires the user and the role that owns this action",
                blocking and is_new,
            )
        )
    if len(public_data) > MAX_OPEN:
        findings.append(
            _finding(
                RULE_OPEN,
                f"{len(public_data) - MAX_OPEN} more routes",
                f"more routes that change data have no authentication dependency "
                f"({len(public_data)} in all; the first {MAX_OPEN} are listed).",
                "put the authentication dependency on the router",
                False,
            )
        )
    return findings[:MAX_FINDINGS]


def _result(
    status: CheckStatus,
    *,
    required: bool,
    started: datetime,
    clock: float,
    text: str,
    why: str | None,
) -> CheckResult:
    failed = status is CheckStatus.FAILED
    return CheckResult(
        name=CHECK_NAME,
        kind=CheckKind.TEST,
        command=COMMAND,
        required=required,
        timeout_seconds=120,
        status=status,
        exit_code=None if status is CheckStatus.SKIPPED else (1 if failed else 0),
        started_at=started,
        ended_at=datetime.now(UTC),
        duration_seconds=time.monotonic() - clock,
        stdout=text,
        failure_category=CiFailureCategory.TEST_FAILURE if failed else None,
        failure_reason=why,
    )


def fastapi_access_check(
    *,
    base_branch: str | None,
    base_candidates: Sequence[str | None] = (),
    mode: GateMode | None = None,
):  # -> HostCheck | None (not imported: recording imports the checks' callers)
    """The CI host check, or ``None`` when the gate is off."""
    mode = mode if mode is not None else load_gate_mode("access_probe")
    if mode is GateMode.OFF:
        return None
    required = mode is GateMode.BLOCKING

    def host_check(repo: Path) -> tuple[CheckResult, list[dict[str, Any]]] | None:
        from gtaf_factory.orchestrator.ui_check.service import resolve_base

        started, clock = datetime.now(UTC), time.monotonic()
        try:
            after = route_access(repo)
            if after is None:
                return None
            before: dict[str, str] | None = None
            base = resolve_base(repo, list(base_candidates), base_branch)
            if base is not None:
                scratch = Path(tempfile.mkdtemp(prefix="factory-base-"))
                try:
                    if write_base_tree(repo, base, scratch):
                        before = route_access(scratch)
                finally:
                    shutil.rmtree(scratch, ignore_errors=True)
        except Exception as exc:  # noqa: BLE001 - a broken check must not fail CI on its own
            logger.exception("route access check could not run")
            return _result(
                CheckStatus.SKIPPED,
                required=False,
                started=started,
                clock=clock,
                text="",
                why=f"skipped: the check could not run ({type(exc).__name__})",
            ), []
        findings = findings_for(before, after, blocking=required)
        text = "\n".join(
            f"{f.rule} {f.path} [{'blocking' if f.blocking else 'advisory'}] {f.message}"
            for f in findings
        )
        text += (
            f"\naccess-routes: {len(after)} route(s) read; base compared: {before is not None}; "
            f"{len(findings)} finding(s)"
        )
        if not findings:
            return _result(
                CheckStatus.PASSED,
                required=required,
                started=started,
                clock=clock,
                text=text,
                why=None,
            ), []
        reason = f"{len(findings)} finding(s): " + ", ".join(sorted({f.rule for f in findings}))
        if not required:
            reason += " (advisory: reported, not blocking)"
        return _result(
            CheckStatus.FAILED,
            required=required,
            started=started,
            clock=clock,
            text=text,
            why=reason,
        ), [f.as_dict() for f in findings]

    return host_check


__all__ = ["fastapi_access_check", "findings_for", "route_access"]
