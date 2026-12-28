"""Two checks on what a change does to the code around it, whatever the stack.

Built from a phone test of the factory's merge requests, where every check passed and the app
still regressed:

* ``IM-01`` **callers not covered** (``impact-coverage``): a change to ``ReadingView`` removed
  Previous/Next from the Timeline book's screens, because the design and the tests only looked at
  the chapter list that used it. For every class the change touched that already existed, the check
  finds the other classes that use it (by name, in the checkout) and reports each one that no
  design scenario and no changed test mentions. The impact text the Engineer is given
  (``orchestrator/impact``) starts from what the story cites; this one starts from the diff.
* ``DL-01`` **a scaling dropped** and ``DL-02`` **a literal repeated** (``duplicate-logic``): the
  year converter multiplied by ``1.03`` for years after the Hijra; a change added the years before
  it with plain subtraction, so the two sides of the same display disagreed. DL-01 fires when added
  code uses an identifier that an existing nearby line combines with a decimal factor, and the added
  code leaves the factor out. DL-02 fires when an added line repeats a decimal literal that already
  appears elsewhere in the file (reuse the function or name the constant).

Both compare ``HEAD`` with the commit the branch started from in the checkout CI validated, using
``git`` and text only (no model, no network). Their modes (off, advisory, blocking) are the
``impact_coverage`` and ``duplicate_logic`` gates in ``policies/quality_gates.yaml``; both start
advisory.
"""

from __future__ import annotations

import re
import subprocess
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.factory_common.ui_check.changes import ChangedFile, collect_changes
from gtaf_factory.schemas.ci_result import CheckKind, CheckStatus, CiFailureCategory
from gtaf_factory.validation_engine.checks.diff_hygiene import Finding, is_test_path
from gtaf_factory.validation_engine.checks.gates import GateMode
from gtaf_factory.validation_engine.models import CheckResult

logger = get_logger(__name__)

IMPACT_CHECK_NAME = "impact-coverage"
IMPACT_COMMAND = "factory: callers of the changed classes against the design and tests"
RULE_CALLERS = "IM-01"
DUPLICATE_CHECK_NAME = "duplicate-logic"
DUPLICATE_COMMAND = "factory: repeated logic in the added code"
RULE_SCALING = "DL-01"
RULE_LITERAL = "DL-02"

MAX_FINDINGS = 25
MAX_FILE_BYTES = 400_000
MAX_USERS_SHOWN = 6
#: Lines around an added block in which an existing line counts as "adjacent".
NEARBY_LINES = 30

_CODE_SUFFIXES = (
    ".dart",
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".kt",
    ".java",
    ".swift",
    ".cs",
    ".go",
)
_CLASS_RE = re.compile(
    r"^[ \t]*(?:abstract[ \t]+|final[ \t]+|sealed[ \t]+|export[ \t]+|default[ \t]+)*"
    r"(?:class|mixin|enum|extension)\s+(\w+)",
    re.M,
)
_DECIMAL_RE = re.compile(r"(?<![\w.])\d+\.\d+(?![\w.])")
_IDENT_RE = re.compile(r"\b[A-Za-z_]\w{3,}\b")
_STATE_RE = re.compile(r"class\s+(_\w+)\s+extends\s+State<(\w+)>")
#: Words that are code, not names worth matching between lines.
_KEYWORDS = frozenset(
    "return const final class static void this super true false null else case break "
    "continue while for if switch default async await print throw try catch int double "
    "String List Map bool var dynamic Widget BuildContext override".split()
)
#: Decimal literals too common to mean anything.
_COMMON_DECIMALS = frozenset({"0.0", "0.5", "1.0", "2.0", "0.1", "100.0", "10.0", "0.25", "0.75"})


# ----- shared ---------------------------------------------------------------------------------


def _result(
    name: str,
    command: str,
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
        name=name,
        kind=CheckKind.LINT,
        command=command,
        required=required,
        timeout_seconds=60,
        status=status,
        exit_code=None if status is CheckStatus.SKIPPED else (1 if failed else 0),
        started_at=started,
        ended_at=datetime.now(UTC),
        duration_seconds=time.monotonic() - clock,
        stdout=stdout,
        failure_category=CiFailureCategory.LINT_FAILURE if failed else None,
        failure_reason=reason,
    )


def _findings_text(name: str, findings: Sequence[Finding]) -> str:
    lines = [
        f"{f.rule} {f.path}{':' + str(f.line) if f.line else ''} "
        f"[{'blocking' if f.blocking else 'advisory'}] {f.message}"
        + (f" | {f.snippet}" if f.snippet else "")
        for f in findings
    ]
    return "\n".join([*lines, f"{name}: {len(findings)} finding(s)"])


def _wrap(
    name: str,
    command: str,
    mode: GateMode,
    analyse: Any,
    base_branch: str | None,
    base_candidates: Sequence[str | None],
):  # -> HostCheck | None
    if mode is GateMode.OFF:
        return None
    required = mode is GateMode.BLOCKING

    def host_check(repo: Path) -> tuple[CheckResult, list[dict[str, Any]]] | None:
        from gtaf_factory.orchestrator.ui_check.service import resolve_base

        started = datetime.now(UTC)
        clock = time.monotonic()
        base = resolve_base(repo, list(base_candidates), base_branch)
        if base is None:
            return _result(
                name,
                command,
                CheckStatus.SKIPPED,
                required=False,
                started=started,
                clock=clock,
                reason="skipped: the checkout does not hold the commit the branch started from",
            ), []
        try:
            findings = list(analyse(repo, base))[:MAX_FINDINGS]
        except (subprocess.SubprocessError, OSError) as exc:
            logger.exception("%s check could not run", name)
            return _result(
                name,
                command,
                CheckStatus.SKIPPED,
                required=False,
                started=started,
                clock=clock,
                reason=f"skipped: the change could not be read ({type(exc).__name__})",
            ), []
        failed = bool(findings)
        reason = None
        if failed:
            reason = (
                f"{len(findings)} finding(s): "
                + ", ".join(sorted({f.rule for f in findings}))
                + ("" if required else " (advisory: reported, not blocking)")
            )
        return (
            _result(
                name,
                command,
                CheckStatus.FAILED if failed else CheckStatus.PASSED,
                required=required,
                started=started,
                clock=clock,
                stdout=_findings_text(name, findings),
                reason=reason,
                failed=failed,
            ),
            [f.as_dict() for f in findings],
        )

    return host_check


def _is_code(path: str) -> bool:
    return path.endswith(_CODE_SUFFIXES) and not is_test_path(path)


def _read(path: Path) -> str | None:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _class_spans(text: str) -> list[tuple[str, int, int]]:
    """``(class name, first line, last line)`` for each class-like declaration of ``text`` (a
    span runs to the next declaration)."""
    starts = [(m.group(1), m.start()) for m in _CLASS_RE.finditer(text)]
    spans = []
    for index, (name, start) in enumerate(starts):
        end = starts[index + 1][1] if index + 1 < len(starts) else len(text)
        spans.append((name, text.count("\n", 0, start) + 1, text.count("\n", 0, end) + 1))
    return spans


# ----- IM-01: the callers of what changed -----------------------------------------------------


def _class_body(text: str, name: str) -> list[str]:
    """The non-blank, stripped lines of class ``name`` in ``text`` ([] when it is not there)."""
    lines = text.splitlines()
    for found, first, last in _class_spans(text):
        if found == name:
            return [ln.strip() for ln in lines[first - 1 : last] if ln.strip()]
    return []


def changed_existing_classes(files: Sequence[ChangedFile]) -> dict[str, str]:
    """Classes that existed before the change and whose existing code it changed: ``{class: path}``.

    Not listed: a class new in this change (no callers to break), and one that only gained code (a
    method added to a provider does not change what its callers get). A class counts when a line it
    had before is gone or rewritten.
    """
    found: dict[str, str] = {}
    for changed in files:
        if changed.status != "modified" or not _is_code(changed.path):
            continue
        before = {m.group(1) for m in _CLASS_RE.finditer(changed.base_text or "")}
        # a Flutter widget's code lives in its private State class: it belongs to the widget
        owners = {m.group(1): m.group(2) for m in _STATE_RE.finditer(changed.text or "")}
        for name, first, last in _class_spans(changed.text or ""):
            owner = owners.get(name, name)
            if name not in before or owner.startswith("_"):
                continue
            if not any(first <= n <= last for n in changed.added):
                continue
            kept = set(_class_body(changed.text or "", name))
            if any(line not in kept for line in _class_body(changed.base_text or "", name)):
                found.setdefault(owner, changed.path)
    return found


def users_of(
    repo: Path, symbol: str, own_path: str, paths: Sequence[str]
) -> list[tuple[str, str, int]]:
    """``(class, file, line)`` of every other class whose body uses ``symbol`` by name."""
    call = re.compile(r"\b" + re.escape(symbol) + r"\b")
    users: list[tuple[str, str, int]] = []
    for path in paths:
        if path == own_path or not _is_code(path):
            continue
        text = _read(repo / path)
        if not text or not call.search(text):
            continue
        owners = {m.group(1): m.group(2) for m in _STATE_RE.finditer(text)}
        listed: set[str] = set()
        for name, first, last in _class_spans(text):
            body = "\n".join(text.splitlines()[first - 1 : last])
            shown = owners.get(name, name)  # a State class is reported as its widget
            if shown != symbol and shown not in listed and call.search(body):
                listed.add(shown)
                users.append((shown, path, first))
    return users


def _scenario_text(design: dict[str, Any] | None) -> str:
    parts: list[str] = []
    for scenario in (design or {}).get("test_scenarios") or []:
        if not isinstance(scenario, dict):
            continue
        parts += [str(scenario.get(k) or "") for k in ("description", "expected_result")]
        parts += [str(s) for s in scenario.get("steps") or []]
        parts += [str(s) for s in scenario.get("preconditions") or []]
        for step in scenario.get("runtime_steps") or []:
            if isinstance(step, dict):
                parts += [str(step.get("target") or ""), str(step.get("value") or "")]
    return "\n".join(parts)


def analyse_callers(
    repo: Path, base: str, design: dict[str, Any] | None, *, blocking: bool = False
) -> list[Finding]:
    files = collect_changes(repo, base, include_worktree=False)
    changed = changed_existing_classes(files)
    if not changed:
        return []
    tracked = [
        p
        for p in subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["git", "ls-files"],
            cwd=repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=True,
        ).stdout.splitlines()
    ]
    covering = (
        _scenario_text(design)
        + "\n"
        + "\n".join(f.text or "" for f in files if is_test_path(f.path) and f.status != "deleted")
    )
    findings: list[Finding] = []
    for symbol, path in sorted(changed.items()):
        users = users_of(repo, symbol, path, tracked)
        uncovered = [u for u in users if not re.search(r"\b" + re.escape(u[0]) + r"\b", covering)]
        if not uncovered:
            continue
        shown = ", ".join(
            f"{name} ({where}:{line})" for name, where, line in uncovered[:MAX_USERS_SHOWN]
        )
        more = len(uncovered) - MAX_USERS_SHOWN
        findings.append(
            Finding(
                rule=RULE_CALLERS,
                blocking=blocking,
                path=path,
                line=0,
                message=(
                    f"{symbol} was changed and is used by {len(users)} other class(es); "
                    f"{len(uncovered)} of them appear in no design scenario and no changed test: "
                    f"{shown}{f' and {more} more' if more > 0 else ''}. Check that the change "
                    "still works for each (other books, other screens, search, highlights) and "
                    "add a scenario or test for the ones it can break."
                ),
                fix=(
                    "Open each listed screen, confirm the behaviour of the changed class there, "
                    "and cover it with a test or a design scenario."
                ),
            )
        )
    return findings


def impact_coverage_check(
    *,
    mode: GateMode,
    design: dict[str, Any] | None,
    base_branch: str | None,
    base_candidates: Sequence[str | None] = (),
):  # -> HostCheck | None
    """The caller-impact host check, or ``None`` when its gate is off."""
    return _wrap(
        IMPACT_CHECK_NAME,
        IMPACT_COMMAND,
        mode,
        lambda repo, base: analyse_callers(repo, base, design, blocking=mode is GateMode.BLOCKING),
        base_branch,
        base_candidates,
    )


# ----- DL-01 / DL-02: logic repeated or half repeated ----------------------------------------


def _identifiers(line: str) -> set[str]:
    return {w for w in _IDENT_RE.findall(line) if w not in _KEYWORDS}


_ARITH_OPERATORS = frozenset("+-*/")


def _in_arithmetic(line: str, names: set[str]) -> set[str]:
    """The ``names`` that sit next to an arithmetic operator (``a - b``, ``x * 1.5``), not only in a
    comparison, an assignment, a condition or a call."""
    found = set()
    for name in names:
        for match in re.finditer(r"\b" + re.escape(name) + r"\b", line):
            before = line[: match.start()].rstrip()[-1:]
            after = line[match.end() :].lstrip()[:2]
            plain_after = after[:1] in _ARITH_OPERATORS and after not in ("->", "=>", "--", "++")
            if before in _ARITH_OPERATORS or plain_after:
                found.add(name)
                break
    return found


def analyse_duplicates(repo: Path, base: str, *, blocking: bool = False) -> list[Finding]:
    findings: list[Finding] = []
    for changed in collect_changes(repo, base, include_worktree=False):
        if changed.status == "deleted" or not _is_code(changed.path) or not changed.text:
            continue
        lines = changed.text.splitlines()
        added = dict(sorted(changed.added.items()))
        if not added:
            continue
        added_numbers = set(added)
        added_literals = {d for text in added.values() for d in _DECIMAL_RE.findall(text)}
        for number, text in added.items():
            if text.lstrip().startswith(("//", "#", "*", "/*")):
                continue
            idents = _identifiers(text)
            literals = set(_DECIMAL_RE.findall(text))
            lo, hi = max(1, number - NEARBY_LINES), min(len(lines), number + NEARBY_LINES)
            for other in range(lo, hi + 1):
                if other in added_numbers or other == number:
                    continue
                existing = lines[other - 1]
                if existing.lstrip().startswith(("//", "#", "*", "/*")):
                    continue
                factors = {d for d in _DECIMAL_RE.findall(existing) if d not in _COMMON_DECIMALS}
                # DL-01: the same name as an existing line, which scales it; this line does not.
                shared = _in_arithmetic(text, idents & _identifiers(existing))
                missing = factors - literals - added_literals
                if shared and missing and "(" in existing:
                    factor = sorted(missing)[0]
                    findings.append(
                        Finding(
                            rule=RULE_SCALING,
                            blocking=blocking,
                            path=changed.path,
                            line=number,
                            message=(
                                f"line {other} uses {', '.join(sorted(shared))} with the factor "
                                f"{factor}; this new line uses it without that factor. If both "
                                "show the same quantity, reuse the existing function or constant "
                                "so the two cannot disagree."
                            ),
                            fix=f"Reuse the logic at {changed.path}:{other} (or explain why not).",
                            snippet=text.strip()[:160],
                        )
                    )
                    break
                # DL-02: a decimal literal repeated from an existing line.
                repeated = (literals - _COMMON_DECIMALS) & factors
                if repeated:
                    findings.append(
                        Finding(
                            rule=RULE_LITERAL,
                            blocking=blocking,
                            path=changed.path,
                            line=number,
                            message=(
                                f"the literal {sorted(repeated)[0]} is already used at line "
                                f"{other}. Name it once and use the name, or reuse that code."
                            ),
                            fix="Extract the shared constant or function.",
                            snippet=text.strip()[:160],
                        )
                    )
                    break
    # one finding per place and rule
    seen: set[tuple[str, str, int]] = set()
    unique = []
    for f in findings:
        key = (f.rule, f.path, f.line)
        if key not in seen:
            seen.add(key)
            unique.append(f)
    return unique[:MAX_FINDINGS]


def duplicate_logic_check(
    *,
    mode: GateMode,
    base_branch: str | None,
    base_candidates: Sequence[str | None] = (),
):  # -> HostCheck | None
    """The repeated-logic host check, or ``None`` when its gate is off."""
    return _wrap(
        DUPLICATE_CHECK_NAME,
        DUPLICATE_COMMAND,
        mode,
        lambda repo, base: analyse_duplicates(repo, base, blocking=mode is GateMode.BLOCKING),
        base_branch,
        base_candidates,
    )
