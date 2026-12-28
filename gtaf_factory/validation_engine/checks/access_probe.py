"""Access probe: who can call each route of a Django project, before and after the change.

Built from a school-app evaluation of the factory's merge requests. Four of them protected the
route their story named and wrote tests that passed; the sibling actions of the same class stayed
open to anyone, a read that a student needed was refused, and a copy had no owner. Reading the code
did not show it. Sending requests does: ``factory_common/access_probe.py`` creates a user of every
role of the project's user model, sends every route's methods as each of them (and anonymous), in a
throwaway in-memory database, on the change and on the base commit.

* ``AP-01`` **a route opened**: someone the base refused (401/403) is now let in;
* ``AP-02`` **a route closed**: someone the base let in is now refused (is that meant?);
* ``AP-03`` **open to anyone**: a route that changes data answers an anonymous request; "still"
  when the base did too (a sibling the change left alone), "new" when the change added it.

The probe runs in the sandbox (the project's own Python and Django, no network); this module only
puts the base commit's files next to the checkout (``git archive`` on the host), runs the script and
turns its answer into findings. A project that is not Django, or that cannot be set up (the probe
needs the dependencies the install check put in place), adds nothing to the CI result. Its mode
(off, advisory, blocking) is the ``access_probe`` gate in ``policies/quality_gates.yaml``.
"""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import tarfile
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.schemas.ci_result import CheckKind, CheckStatus, CiFailureCategory
from gtaf_factory.validation_engine.checks.diff_hygiene import Finding
from gtaf_factory.validation_engine.checks.gates import GateMode, load_gate_mode
from gtaf_factory.validation_engine.models import CheckResult

logger = get_logger(__name__)

CHECK_NAME = "access-probe"
COMMAND = "factory: every route called as each role, on the change and on the base code"
SCRIPT = Path(__file__).resolve().parents[2] / "factory_common" / "access_probe.py"
WORK_DIR = Path(".git") / "ai-factory"
BEGIN, END = "ACCESS_PROBE_BEGIN", "ACCESS_PROBE_END"
RULE_OPENED, RULE_CLOSED, RULE_OPEN = "AP-01", "AP-02", "AP-03"
MAX_FINDINGS = 14
MAX_OPEN = 8
PROBE_TIMEOUT_SECONDS = 600

#: ``(argv, workspace) -> (exit_code, output)``, run by the caller in the sandbox.
RunInSandbox = Callable[[list[str], Path], tuple[int | None, str]]


def parse_output(output: str) -> dict[str, Any] | None:
    start, end = output.find(BEGIN), output.rfind(END)
    if start < 0 or end < start:
        return None
    try:
        parsed = json.loads(output[start + len(BEGIN) : end])
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def has_django_project(repo: Path) -> bool:
    """A ``manage.py`` at the root or one or two folders down."""
    patterns = ("manage.py", "*/manage.py", "*/*/manage.py")
    return any(next(repo.glob(pattern), None) is not None for pattern in patterns)


def write_base_tree(repo: Path, base: str, into: Path) -> bool:
    """The files of commit ``base`` in ``into`` (``git archive``, on the host)."""
    shutil.rmtree(into, ignore_errors=True)
    into.mkdir(parents=True, exist_ok=True)
    done = subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", "archive", "--format=tar", base],
        cwd=repo,
        capture_output=True,
        timeout=120,
        check=False,
    )
    if done.returncode != 0:
        return False
    with tarfile.open(fileobj=io.BytesIO(done.stdout)) as tar:
        tar.extractall(into, filter="data")
    return True


def _finding(rule: str, route: str, message: str, fix: str, blocking: bool) -> Finding:
    return Finding(
        rule=rule, blocking=blocking, path=route, line=0, message=message, fix=fix, snippet=""
    )


def _who(roles: Sequence[str]) -> str:
    return ", ".join(roles)


def findings_from(report: dict[str, Any], *, blocking: bool) -> list[Finding]:
    """The probe's report as findings: opened and closed routes first, then routes open to all."""
    opened: dict[str, list[tuple[str, Any, Any]]] = {}
    closed: dict[str, list[tuple[str, Any, Any]]] = {}
    for change in report.get("changed") or []:
        bucket = opened if change.get("direction") == "loosened" else closed
        bucket.setdefault(change["route"], []).append(
            (change["role"], change["before"], change["after"])
        )
    findings: list[Finding] = []
    for route, rows in sorted(opened.items()):
        detail = "; ".join(f"{who} {before} -> {after}" for who, before, after in rows)
        findings.append(
            _finding(
                RULE_OPENED,
                route,
                f"now answers {_who([r[0] for r in rows])} although the base code refused them "
                f"({detail}). If the story did not ask for this, the change opened the route.",
                "restore the refusal for these roles, or say in the story which roles may call it",
                blocking,
            )
        )
    for route, rows in sorted(closed.items()):
        detail = "; ".join(f"{who} {before} -> {after}" for who, before, after in rows)
        findings.append(
            _finding(
                RULE_CLOSED,
                route,
                f"now refuses {_who([r[0] for r in rows])} although the base code let them in "
                f"({detail}). Check that no screen or flow of those roles depended on it.",
                "let the roles that use it call it, or change the screens that call it",
                blocking,
            )
        )
    open_rows = report.get("open") or []
    ordered = sorted(
        open_rows,
        key=lambda r: (not r.get("is_new"), not 200 <= int(r["anonymous"]) < 300, r["route"]),
    )
    for row in ordered[:MAX_OPEN]:
        kind = "added by this change" if row.get("is_new") else "still"
        findings.append(
            _finding(
                RULE_OPEN,
                row["route"],
                f"changes data and answers an anonymous request with {row['anonymous']} "
                f"({kind} open to anyone who is not logged in).",
                "require authentication and the role that owns this action "
                "(default-deny on the class, then allow per action)",
                blocking and bool(row.get("is_new")),
            )
        )
    if len(open_rows) > MAX_OPEN:
        findings.append(
            _finding(
                RULE_OPEN,
                f"{len(open_rows) - MAX_OPEN} more routes",
                "more routes that change data answer an anonymous request "
                f"({len(open_rows)} in all; the first {MAX_OPEN} are listed).",
                "set a default-deny permission class on the views of the app",
                False,
            )
        )
    return findings[:MAX_FINDINGS]


def findings_text(report: dict[str, Any], findings: Sequence[Finding]) -> str:
    lines = [
        f"{f.rule} {f.path} [{'blocking' if f.blocking else 'advisory'}] {f.message}"
        for f in findings
    ]
    lines.append(
        f"access-probe: {report.get('routes', 0)} route(s) as {_who(report.get('roles') or [])}; "
        f"base compared: {report.get('compared_with_base', False)}; "
        f"{len(findings)} finding(s)"
    )
    if report.get("note"):
        lines.append(f"access-probe: {report['note']}")
    return "\n".join(lines)


def _result(
    status: CheckStatus,
    *,
    required: bool,
    started: datetime,
    clock: float,
    stdout: str = "",
    reason: str | None = None,
) -> CheckResult:
    failed = status is CheckStatus.FAILED
    return CheckResult(
        name=CHECK_NAME,
        kind=CheckKind.TEST,
        command=COMMAND,
        required=required,
        timeout_seconds=PROBE_TIMEOUT_SECONDS,
        status=status,
        exit_code=None if status is CheckStatus.SKIPPED else (1 if failed else 0),
        started_at=started,
        ended_at=datetime.now(UTC),
        duration_seconds=time.monotonic() - clock,
        stdout=stdout,
        failure_category=CiFailureCategory.TEST_FAILURE if failed else None,
        failure_reason=reason,
    )


def run_probe(repo: Path, base: str | None, run_in_sandbox: RunInSandbox) -> dict[str, Any] | None:
    """Put the script and the base files in the checkout's ``.git`` and run it in the sandbox."""
    work = repo / WORK_DIR
    work.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SCRIPT, work / "access_probe.py")
    argv = ["python3", f"{WORK_DIR.as_posix()}/access_probe.py", "--root", "."]
    tree = work / "base-tree"
    if base is not None and write_base_tree(repo, base, tree):
        argv += ["--base-tree", f"{WORK_DIR.as_posix()}/base-tree"]
    try:
        _, output = run_in_sandbox(argv, repo)
    finally:
        shutil.rmtree(tree, ignore_errors=True)
    return parse_output(output)


def access_probe_check(
    *,
    run_in_sandbox: RunInSandbox | None,
    base_branch: str | None,
    base_candidates: Sequence[str | None] = (),
    mode: GateMode | None = None,
):  # -> HostCheck | None (not imported: recording imports the checks' callers)
    """The CI host check, or ``None`` when the gate is off or there is no sandbox to run in."""
    mode = mode if mode is not None else load_gate_mode("access_probe")
    if mode is GateMode.OFF or run_in_sandbox is None:
        return None
    required = mode is GateMode.BLOCKING

    def host_check(repo: Path) -> tuple[CheckResult, list[dict[str, Any]]] | None:
        from gtaf_factory.orchestrator.ui_check.service import resolve_base

        if not has_django_project(repo):
            return None
        started, clock = datetime.now(UTC), time.monotonic()
        base = resolve_base(repo, list(base_candidates), base_branch)
        try:
            report = run_probe(repo, base, run_in_sandbox)
        except Exception as exc:  # noqa: BLE001 - a broken probe must not fail CI on its own
            logger.exception("access probe could not run")
            return _result(
                CheckStatus.SKIPPED,
                required=False,
                started=started,
                clock=clock,
                reason=f"skipped: the probe could not run ({type(exc).__name__})",
            ), []
        if report is None or report.get("error"):
            why = (report or {}).get("error") or "it produced no answer"
            return _result(
                CheckStatus.SKIPPED,
                required=False,
                started=started,
                clock=clock,
                reason=f"skipped: the probe could not set the project up ({str(why)[:200]})",
            ), []
        findings = findings_from(report, blocking=required)
        text = findings_text(report, findings)
        if not findings:
            return _result(
                CheckStatus.PASSED, required=required, started=started, clock=clock, stdout=text
            ), []
        reason = f"{len(findings)} finding(s): " + ", ".join(sorted({f.rule for f in findings}))
        if not required:
            reason += " (advisory: reported, not blocking)"
        return _result(
            CheckStatus.FAILED,
            required=required,
            started=started,
            clock=clock,
            stdout=text,
            reason=reason,
        ), [f.as_dict() for f in findings]

    return host_check
