"""Diff hygiene: what a change should not contain, whatever the stack.

Built from the audit of six Flutter merge requests, where every check passed and the diff still held:

* ``DH-01`` **diff noise**: a file whose change is mostly whitespace or re-indentation (one MR moved
  ~300 lines of ``ReadingView`` one level deeper). It hides the real change from the reviewer and
  breaks ``git blame``. The engineer prompt has said "do not reformat unrelated code" since v1;
  nothing checked it.
* ``DH-02`` **error swallowing**: a new error handler in production code whose body is empty or only
  logs (one MR wrapped ``BkProvider.init`` in ``try { ... } catch (e) { print(e) }`` so its tests
  could run without a database). Patterns per language come from ``gtaf_factory.stacks.adapters``.
* ``DH-03`` **tests removed**: a deleted test file, or fewer test declarations in a test file than
  before (a regression test cannot be dropped to make the suite pass).

It compares ``HEAD`` with the commit the branch started from, in the checkout CI validated, using
``git`` only (no model, no network). Its mode (off, advisory, blocking) is the
``diff_hygiene`` gate in ``policies/quality_gates.yaml``.
"""

from __future__ import annotations

import re
import subprocess
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.schemas.ci_result import CheckKind, CheckStatus, CiFailureCategory
from gtaf_factory.stacks.adapters import LanguageRules, language_for_path
from gtaf_factory.validation_engine.checks.gates import (
    DiffHygieneSettings,
    GateMode,
    load_diff_hygiene,
)
from gtaf_factory.validation_engine.models import CheckResult

logger = get_logger(__name__)

CHECK_NAME = "diff-hygiene"
COMMAND = "factory: diff hygiene against the branch's base"
RULE_PREFIX = "DH-"
RULE_NOISE = "DH-01"
RULE_SWALLOW = "DH-02"
RULE_TESTS_REMOVED = "DH-03"
RULE_UNEXPLAINED = "DH-04"
RULE_CHECKLIST = "DH-05"
GIT_TIMEOUT_SECONDS = 60
MAX_FINDINGS = 40

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(?P<start>\d+)(?:,\d+)? @@")
_TEST_PATH_RE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|spec|specs|integration_test|androidTest|testFixtures)/"
    r"|(?:^|/)test_[^/]+\.py$|_test\.[a-z]+$|\.(?:test|spec)\.[a-z]+$|Tests?\.(?:java|kt|cs|swift)$",
    re.I,
)
_TEST_NAME_RE = re.compile(r"""['"]([^'"]{1,200})['"]|def\s+(test_\w+)|func\s+(Test\w*)""")


@dataclass(frozen=True)
class Finding:
    rule: str
    blocking: bool
    path: str
    line: int
    message: str
    fix: str
    snippet: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def is_test_path(path: str) -> bool:
    return bool(_TEST_PATH_RE.search(path.replace("\\", "/")))


# ----- git ------------------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", "-c", "core.quotepath=off", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=GIT_TIMEOUT_SECONDS,
        check=True,
    )
    return done.stdout


def _numstat(repo: Path, base: str, *extra: str) -> dict[str, int]:
    """Changed lines (added + deleted) per path; binary files are left out."""
    out: dict[str, int] = {}
    for line in _git(repo, "diff", "--numstat", "-M", *extra, base, "HEAD").splitlines():
        parts = line.split("\t")
        if len(parts) < 3 or parts[0] == "-" or parts[1] == "-":
            continue
        path = parts[-1]
        if " => " in path:  # a rename: keep the new name
            path = re.sub(r"\{[^{}]* => ([^{}]*)\}", r"\1", path).split(" => ")[-1]
        out[path] = int(parts[0]) + int(parts[1])
    return out


@dataclass
class _FileHunks:
    added: list[tuple[int, list[str]]]  # (first new line number, contiguous added lines)
    removed: list[str]


def _hunks(repo: Path, base: str) -> dict[str, _FileHunks]:
    """Added blocks (with their new line numbers) and removed lines per file, from ``-U0``."""
    files: dict[str, _FileHunks] = {}
    current: _FileHunks | None = None
    block: list[str] = []
    block_start = 0
    next_line = 0

    def close() -> None:
        nonlocal block
        if current is not None and block:
            current.added.append((block_start, block))
        block = []

    for raw in _git(repo, "diff", "-U0", "-M", "--no-color", base, "HEAD").splitlines():
        if raw.startswith("diff --git "):
            close()
            current = None
        elif raw.startswith("+++ "):
            target = raw[4:]
            path = target[2:] if target.startswith("b/") else target
            current = None if path == "/dev/null" else files.setdefault(path, _FileHunks([], []))
        elif raw.startswith("--- "):
            continue
        elif raw.startswith("@@"):
            close()
            match = _HUNK_RE.match(raw)
            next_line = int(match["start"]) if match else 0
        elif raw.startswith("+") and current is not None:
            if not block:
                block_start = next_line
            block.append(raw[1:])
            next_line += 1
        elif raw.startswith("-") and current is not None:
            close()
            current.removed.append(raw[1:])
        else:
            close()
    close()
    return files


def _deleted_paths(repo: Path, base: str) -> list[str]:
    out = []
    for line in _git(repo, "diff", "--name-status", "-M", base, "HEAD").splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0] == "D":
            out.append(parts[1])
    return out


# ----- rules ----------------------------------------------------------------------------------


def _noise(repo: Path, base: str, settings: DiffHygieneSettings, blocking: bool) -> list[Finding]:
    total = _numstat(repo, base)
    ignoring_space = _numstat(repo, base, "-w", "--ignore-blank-lines")
    findings = []
    for path, changed in sorted(total.items()):
        whitespace = changed - ignoring_space.get(path, 0)
        if (
            whitespace >= settings.whitespace_min_lines
            and changed
            and whitespace / changed >= settings.whitespace_min_ratio
        ):
            findings.append(
                Finding(
                    rule=RULE_NOISE,
                    blocking=blocking,
                    path=path,
                    line=0,
                    message=(
                        f"{whitespace} of the {changed} changed lines differ only in whitespace or "
                        "indentation; they hide the real change from review"
                    ),
                    fix=(
                        "Undo the re-indentation and reformatting: change only the lines the story "
                        "needs, in the file's existing layout."
                    ),
                )
            )
    return findings


def _strip_comments(lines: Sequence[str], rules: LanguageRules) -> str:
    kept = [ln for ln in lines if not ln.lstrip().startswith(rules.line_comment)]
    return "\n".join(kept)


def _swallowing(hunks: dict[str, _FileHunks], blocking: bool) -> list[Finding]:
    findings = []
    for path, file_hunks in sorted(hunks.items()):
        rules = language_for_path(path)
        if rules is None or not rules.swallow_patterns or is_test_path(path):
            continue
        for start, block in file_hunks.added:
            text = _strip_comments(block, rules)
            for pattern in rules.swallow_patterns:
                for match in pattern.finditer(text):
                    line = start + text.count("\n", 0, match.start())
                    snippet = " ".join(match.group(0).split())[:160]
                    findings.append(
                        Finding(
                            rule=RULE_SWALLOW,
                            blocking=blocking,
                            path=path,
                            line=line,
                            message=(
                                "new error handler hides the error (its body is empty or only "
                                "logs it)"
                            ),
                            fix=(
                                "Handle the error (recover, report it to the user, or rethrow). "
                                "Never catch errors in production code only so that a test can "
                                "run: give the test a fake instead."
                            ),
                            snippet=snippet,
                        )
                    )
    return findings


def _test_names(lines: Sequence[str], rules: LanguageRules) -> list[str]:
    names = []
    for line in lines:
        if any(p.search(line) for p in rules.test_declarations):
            found = _TEST_NAME_RE.search(line)
            names.append(next((g for g in found.groups() if g), line.strip()) if found else line)
    return names


def _removed_tests(
    repo: Path, base: str, hunks: dict[str, _FileHunks], blocking: bool
) -> list[Finding]:
    findings = [
        Finding(
            rule=RULE_TESTS_REMOVED,
            blocking=blocking,
            path=path,
            line=0,
            message="a test file was deleted",
            fix="Keep the existing tests; change one only when the story changes that behaviour.",
        )
        for path in _deleted_paths(repo, base)
        if is_test_path(path)
    ]
    for path, file_hunks in sorted(hunks.items()):
        rules = language_for_path(path)
        if rules is None or not rules.test_declarations or not is_test_path(path):
            continue
        added = _test_names([ln for _, block in file_hunks.added for ln in block], rules)
        removed = [n for n in _test_names(file_hunks.removed, rules) if n not in added]
        if removed:
            shown = ", ".join(repr(n) for n in removed[:3])
            findings.append(
                Finding(
                    rule=RULE_TESTS_REMOVED,
                    blocking=blocking,
                    path=path,
                    line=0,
                    message=f"{len(removed)} existing test(s) removed: {shown}",
                    fix=(
                        "Keep the existing tests; change one only when the story changes that "
                        "behaviour, and say so in the change."
                    ),
                )
            )
    return findings


def _unexplained(
    hunks: dict[str, _FileHunks], ledger: dict[str, Any] | None, blocking: bool
) -> list[Finding]:
    """DH-04: a changed file the Engineer's change ledger gives no reason for (WS3)."""
    if not ledger or ledger.get("status") != "ok":
        return []
    from gtaf_factory.orchestrator.engineer.ledger import unexplained_files

    return [
        Finding(
            rule=RULE_UNEXPLAINED,
            blocking=blocking,
            path=path,
            line=0,
            message="changed, but the change ledger gives no reason for it",
            fix=(
                "Undo the change if the story does not need it; otherwise add the file and the "
                "reason to .git/ai-factory/ledger.json."
            ),
        )
        for path in unexplained_files(ledger, sorted(hunks))[:10]
    ]


def _checklist(repo: Path, ledger: dict[str, Any] | None, blocking: bool) -> list[Finding]:
    """DH-05: a row of the Engineer's pre-finish checklist that points at nothing."""
    if not ledger or ledger.get("status") != "ok":
        return []
    from gtaf_factory.orchestrator.engineer.ledger import checklist_problems

    return [
        Finding(
            rule=RULE_CHECKLIST,
            blocking=blocking,
            path=".git/ai-factory/ledger.json",
            line=0,
            message=f"checklist row {rid} {problem}",
            fix="Point the row at the code and test that do it, or say in 'gap' why there is none.",
        )
        for rid, problem in checklist_problems(ledger, repo)[:10]
    ]


def analyse(
    repo: Path,
    base: str,
    settings: DiffHygieneSettings | None = None,
    ledger: dict[str, Any] | None = None,
) -> list[Finding]:
    """Every diff-hygiene finding of ``HEAD`` against ``base`` in the checkout at ``repo``."""
    settings = settings or DiffHygieneSettings()
    blocking = settings.mode is GateMode.BLOCKING
    hunks = _hunks(repo, base)
    findings = [
        *_noise(repo, base, settings, blocking),
        *_swallowing(hunks, blocking),
        *_removed_tests(repo, base, hunks, blocking),
        *_unexplained(hunks, ledger, blocking),
        *_checklist(repo, ledger, blocking),
    ]
    return findings[:MAX_FINDINGS]


# ----- the host check -------------------------------------------------------------------------


def _result(
    status: CheckStatus,
    *,
    required: bool,
    started: datetime,
    clock: float,
    stdout: str = "",
    reason: str | None = None,
    failed: bool = False,
) -> CheckResult:
    return CheckResult(
        name=CHECK_NAME,
        kind=CheckKind.LINT,
        command=COMMAND,
        required=required,
        timeout_seconds=GIT_TIMEOUT_SECONDS,
        status=status,
        exit_code=None if status is CheckStatus.SKIPPED else (1 if failed else 0),
        started_at=started,
        ended_at=datetime.now(UTC),
        duration_seconds=time.monotonic() - clock,
        stdout=stdout,
        failure_category=CiFailureCategory.LINT_FAILURE if failed else None,
        failure_reason=reason,
    )


def findings_text(findings: Sequence[Finding]) -> str:
    lines = [
        f"{f.rule} {f.path}{':' + str(f.line) if f.line else ''} "
        f"[{'blocking' if f.blocking else 'advisory'}] {f.message}"
        + (f" | {f.snippet}" if f.snippet else "")
        for f in findings
    ]
    return "\n".join([*lines, f"diff-hygiene: {len(findings)} finding(s)"])


def diff_hygiene_check(
    *,
    base_branch: str | None,
    base_candidates: Sequence[str | None] = (),
    settings: DiffHygieneSettings | None = None,
    ledger: dict[str, Any] | None = None,
):  # -> HostCheck | None (not imported: recording imports the checks' callers)
    """The CI host check, or ``None`` when the gate is off."""
    settings = settings or load_diff_hygiene()
    if settings.mode is GateMode.OFF:
        return None
    required = settings.mode is GateMode.BLOCKING

    def host_check(repo: Path) -> tuple[CheckResult, list[dict[str, Any]]] | None:
        from gtaf_factory.orchestrator.ui_check.service import resolve_base

        started = datetime.now(UTC)
        clock = time.monotonic()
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
            findings = analyse(repo, base, settings, ledger)
        except (subprocess.SubprocessError, OSError) as exc:
            logger.exception("diff hygiene check could not run")
            return _result(
                CheckStatus.SKIPPED,
                required=False,
                started=started,
                clock=clock,
                reason=f"skipped: git could not compare the change ({type(exc).__name__})",
            ), []
        failed = bool(findings)
        status = CheckStatus.FAILED if failed else CheckStatus.PASSED
        reason = None
        if failed:
            reason = (
                f"{len(findings)} diff hygiene finding(s): "
                + ", ".join(sorted({f.rule for f in findings}))
                + ("" if required else " (advisory: reported, not blocking)")
            )
        return (
            _result(
                status,
                required=required,
                started=started,
                clock=clock,
                stdout=findings_text(findings),
                reason=reason,
                failed=failed,
            ),
            [f.as_dict() for f in findings],
        )

    return host_check
