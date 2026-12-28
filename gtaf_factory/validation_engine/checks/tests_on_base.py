"""Tests-discriminate: do the change's tests actually test the change? (WS4, Phase 2)

A test that passes on the code *before* the change cannot tell the change apart from no change.
In the audit of six Flutter merge requests, every MR added tests and every suite passed, yet the tests
used invented values that encoded the bug, and one named "renders ... unchanged" asserted changed
output. This check runs the change's own tests against the *base* production code:

1. in the CI checkout, the changed production files are put back to their base content (working
   tree only; the index and commits are untouched) while the new and changed tests stay;
2. each test file is run alone with the repository's own test command, in the sandbox, offline;
3. the checkout is restored, whatever happens.

Each test file's intent comes from the Engineer's change ledger (``tests[].intent``), else from the
design's scenarios, else a new test file is taken as ``new_behaviour``:

* ``TD-01`` a ``new_behaviour`` test that passes on the base code does not test the change;
* ``TD-02`` a ``preserved_behaviour`` test that fails on the base code means the change alters
  behaviour that was meant to stay (or the test is mislabelled).

A test that cannot run on the base code at all (it needs code the change adds) counts as failing
there: right for a new behaviour, a TD-02 for a preserved one. Advisory by default
(``policies/quality_gates.yaml``: ``tests_discriminate``).
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.schemas.ci_result import CheckKind, CheckStatus, CiFailureCategory
from gtaf_factory.validation_engine.checks.diff_hygiene import Finding, is_test_path
from gtaf_factory.validation_engine.checks.gates import GateMode
from gtaf_factory.validation_engine.models import CheckResult

logger = get_logger(__name__)

CHECK_NAME = "tests-discriminate"
COMMAND = "factory: the change's tests, run on the base production code"
RULE_NOT_DISCRIMINATING = "TD-01"
RULE_PRESERVED_FAILS = "TD-02"
MAX_TEST_FILES = 6
PER_FILE_TIMEOUT_SECONDS = 300
GIT_TIMEOUT = 60

#: ``(argv, workspace) -> (exit_code, output)``; the caller runs it in the sandbox.
RunTests = Callable[[list[str], Path], tuple[int | None, str]]


@dataclass(frozen=True)
class FileOutcome:
    path: str
    intent: str
    passed_on_base: bool
    output_tail: str


def _git(repo: Path, *args: str, binary: bool = False) -> Any:
    done = subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", "-c", "core.quotepath=off", *args],
        cwd=repo,
        capture_output=True,
        timeout=GIT_TIMEOUT,
        check=True,
    )
    return done.stdout if binary else done.stdout.decode("utf-8", errors="replace")


def _changes(repo: Path, base: str) -> list[tuple[str, str]]:
    """``(status, path)`` of HEAD against ``base`` (renames as delete + add)."""
    out: list[tuple[str, str]] = []
    for line in _git(repo, "diff", "--name-status", "--no-renames", base, "HEAD").splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            out.append((parts[0][:1], parts[-1]))
    return out


def intents_from(ledger: dict[str, Any] | None, design: dict[str, Any] | None) -> dict[str, str]:
    """Test file -> intent, from the ledger (a file with mixed intents counts as preserved: the
    stricter reading) and, failing that, nothing (the design names scenarios, not files)."""
    intents: dict[str, str] = {}
    if ledger and ledger.get("status") == "ok":
        for test in ledger.get("tests") or []:
            path, intent = test.get("file"), test.get("intent")
            if not path or not intent:
                continue
            if intents.get(path) not in (None, intent):
                intents[path] = "preserved_behaviour"
            else:
                intents[path] = intent
    return intents


class _BaseProduction:
    """Context manager: the changed production files at their base content, then restored."""

    def __init__(self, repo: Path, base: str, changes: Sequence[tuple[str, str]]) -> None:
        self.repo, self.base = repo, base
        self.production = [(s, p) for s, p in changes if not is_test_path(p)]
        self.saved: dict[str, bytes | None] = {}

    def __enter__(self) -> _BaseProduction:
        for status, path in self.production:
            target = self.repo / path
            self.saved[path] = target.read_bytes() if target.exists() else None
            if status == "A":  # added by the change: absent on the base
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(_git(self.repo, "show", f"{self.base}:{path}", binary=True))
        return self

    def __exit__(self, *_: object) -> None:
        for path, content in self.saved.items():
            target = self.repo / path
            if content is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)


def analyse(
    repo: Path,
    base: str,
    test_argv: list[str],
    run_tests: RunTests,
    intents: dict[str, str],
    *,
    blocking: bool = False,
) -> tuple[list[Finding], list[FileOutcome], str | None]:
    """``(findings, outcomes, skip_reason)``."""
    changes = _changes(repo, base)
    tests = [p for s, p in changes if s in {"A", "M"} and is_test_path(p)][:MAX_TEST_FILES]
    if not tests:
        return [], [], "the change adds or changes no test file"
    if not any(not is_test_path(p) for _, p in changes):
        return [], [], "the change touches only tests"
    outcomes: list[FileOutcome] = []
    with _BaseProduction(repo, base, changes):
        for path in tests:
            added = any(s == "A" and p == path for s, p in changes)
            intent = intents.get(path) or ("new_behaviour" if added else "preserved_behaviour")
            exit_code, output = run_tests([*test_argv, path], repo)
            outcomes.append(FileOutcome(path, intent, exit_code == 0, output[-400:]))
    findings: list[Finding] = []
    for o in outcomes:
        if o.intent == "new_behaviour" and o.passed_on_base:
            findings.append(
                Finding(
                    rule=RULE_NOT_DISCRIMINATING,
                    blocking=blocking,
                    path=o.path,
                    line=0,
                    message=(
                        "these tests pass on the code before the change, so they do not test it"
                    ),
                    fix=(
                        "Make the tests fail without the change: assert the new behaviour with "
                        "real values (including boundaries), not something the old code already "
                        "does."
                    ),
                )
            )
        if o.intent == "preserved_behaviour" and not o.passed_on_base:
            findings.append(
                Finding(
                    rule=RULE_PRESERVED_FAILS,
                    blocking=blocking,
                    path=o.path,
                    line=0,
                    message=(
                        "tests meant to show unchanged behaviour fail on the code before the "
                        "change: the change alters that behaviour, or the tests are mislabelled"
                    ),
                    fix=(
                        "If the behaviour must stay, fix the code; if the story changes it, "
                        "declare it as a behaviour change and mark the tests new_behaviour."
                    ),
                    snippet=" ".join(o.output_tail.split())[-160:],
                )
            )
    return findings, outcomes, None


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
        timeout_seconds=PER_FILE_TIMEOUT_SECONDS * MAX_TEST_FILES,
        status=status,
        exit_code=None if status is CheckStatus.SKIPPED else (1 if failed else 0),
        started_at=started,
        ended_at=datetime.now(UTC),
        duration_seconds=time.monotonic() - clock,
        stdout=stdout,
        failure_category=CiFailureCategory.TEST_FAILURE if failed else None,
        failure_reason=reason,
    )


def tests_discriminate_check(
    *,
    mode: GateMode,
    test_argv: list[str] | None,
    run_tests: RunTests | None,
    base_branch: str | None,
    base_candidates: Sequence[str | None] = (),
    ledger: dict[str, Any] | None = None,
    design: dict[str, Any] | None = None,
):  # -> HostCheck | None
    """The host check, or ``None`` when the gate is off or there is no test command or runner."""
    if mode is GateMode.OFF or not test_argv or run_tests is None:
        return None
    required = mode is GateMode.BLOCKING
    intents = intents_from(ledger, design)

    def host_check(repo: Path) -> tuple[CheckResult, list[dict[str, Any]]] | None:
        from gtaf_factory.orchestrator.ui_check.service import resolve_base

        started, clock = datetime.now(UTC), time.monotonic()
        base = resolve_base(repo, list(base_candidates), base_branch)
        if base is None:
            return _result(
                CheckStatus.SKIPPED,
                required=False,
                started=started,
                clock=clock,
                reason="skipped: the checkout does not hold the commit the branch started from",
            ), []
        try:
            findings, outcomes, skip = analyse(
                repo, base, list(test_argv), run_tests, intents, blocking=required
            )
        except (subprocess.SubprocessError, OSError) as exc:
            logger.exception("tests-discriminate could not run")
            return _result(
                CheckStatus.SKIPPED,
                required=False,
                started=started,
                clock=clock,
                reason=f"skipped: could not prepare the base code ({type(exc).__name__})",
            ), []
        if skip:
            return _result(
                CheckStatus.SKIPPED,
                required=False,
                started=started,
                clock=clock,
                reason=f"skipped: {skip}",
            ), []
        lines = [
            f"{o.path} [{o.intent}] on base: {'passes' if o.passed_on_base else 'fails'}"
            for o in outcomes
        ]
        lines += [f"{f.rule} {f.path}: {f.message}" for f in findings]
        status = CheckStatus.FAILED if findings else CheckStatus.PASSED
        reason = (
            f"{len(findings)} test file(s) do not discriminate the change"
            + ("" if required else " (advisory: reported, not blocking)")
            if findings
            else None
        )
        return _result(
            status,
            required=required,
            started=started,
            clock=clock,
            stdout="\n".join(lines),
            reason=reason,
        ), [f.as_dict() for f in findings]

    return host_check
