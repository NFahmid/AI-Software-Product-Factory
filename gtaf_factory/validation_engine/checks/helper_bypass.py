"""Helper bypass: code that skips the project's shared request helper (JavaScript and TypeScript).

Built from a school-app evaluation of the factory's merge requests. A story asked the whiteboard
page to renew the user's session "the way other pages do". The project has a helper for that
(``authenticatedFetch``: it sends the token and renews it on a 401); the whiteboard API file calls
``fetch()`` with its own copy of the header and never renews. The change added a second renewal
mechanism and left that file as it was, so an expired token still failed.

* ``HB-01`` **a new bypass**: a changed file adds a ``fetch()`` call with its own authorisation
  while the project has a helper that does it (and renews the session). Use the helper.
* ``HB-02`` **a bypass the story is about**: the story concerns the session, the token or sign-in,
  and a file still calls ``fetch()`` around the helper. The file is not necessarily in the change;
  fixing it (using the helper) is the change.

Only text is read (``gtaf_factory.agents.repo_profile.helpers``), with ``git`` for the diff: no model, no
network. Its mode (off, advisory, blocking) is the ``helper_bypass`` gate in
``policies/quality_gates.yaml``.
"""

from __future__ import annotations

import re
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtaf_factory.agents.repo_profile.helpers import (
    find_bypasses,
    find_wrappers,
    is_source,
    read_sources,
)
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.schemas.ci_result import CheckKind, CheckStatus, CiFailureCategory
from gtaf_factory.validation_engine.checks.diff_hygiene import _git, _hunks
from gtaf_factory.validation_engine.checks.gates import GateMode, load_gate_mode
from gtaf_factory.validation_engine.models import CheckResult

logger = get_logger(__name__)

CHECK_NAME = "helper-bypass"
COMMAND = "factory: calls that bypass the project's shared request helper"
RULE_ADDED = "HB-01"
RULE_STORY = "HB-02"
GIT_TIMEOUT_SECONDS = 60
MAX_FINDINGS = 12
MIN_HELPER_USES = 3

#: A story about keeping a session alive. Words about being logged in or out are not enough:
#: every access-control story says them, and none of them is about renewing a token.
_SESSION_RE = re.compile(
    r"(?i)\b(session|tokens?|refresh\w*|renew\w*|expir\w*|time[ds]?[ -]?out)\b"
)
_BARE_FETCH_RE = re.compile(r"(?<![\w.$])fetch\s*\(")
_AUTH_RE = re.compile(r"Authorization|getAccessToken|accessToken|Bearer", re.I)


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
        return {
            "rule": self.rule,
            "blocking": self.blocking,
            "path": self.path,
            "line": self.line,
            "message": self.message,
            "fix": self.fix,
            "snippet": self.snippet,
        }


def is_session_story(text: str) -> bool:
    """Whether the story's words are about the session, the token or signing in."""
    return bool(_SESSION_RE.search(text or ""))


def _source_files(repo: Path) -> list[str]:
    try:
        out = _git(repo, "ls-files")
    except (subprocess.SubprocessError, OSError):
        return []
    return [line for line in out.splitlines() if is_source(line)]


def analyse(
    repo: Path, base: str, *, story_text: str = "", blocking: bool = False
) -> list[Finding]:
    """Every helper-bypass finding of ``HEAD`` against ``base`` in the checkout at ``repo``."""
    texts = read_sources(repo, _source_files(repo))
    wrappers = [w for w in find_wrappers(texts) if w.uses >= MIN_HELPER_USES]
    if not wrappers:
        return []
    helper = next((w for w in wrappers if w.renews), wrappers[0])
    all_bypasses = find_bypasses(texts, [helper], partial=True)
    bypasses = [b for b in all_bypasses if not b.partial]
    bypass_paths = {b.path for b in bypasses}
    findings: list[Finding] = []

    hunks = _hunks(repo, base)
    for path, changed in sorted(hunks.items()):
        if not is_source(path) or path == helper.path:
            continue
        text = texts.get(path, "")
        for first, lines in changed.added:
            for offset, line in enumerate(lines):
                if _BARE_FETCH_RE.search(line) and (_AUTH_RE.search(text) or path in bypass_paths):
                    findings.append(
                        Finding(
                            rule=RULE_ADDED,
                            blocking=blocking,
                            path=path,
                            line=first + offset,
                            message=(
                                f"calls fetch() directly with its own authorisation; the project "
                                f"has {helper.name} ({helper.path}:{helper.line}) for this"
                                + (
                                    ", which also renews the session on a 401"
                                    if helper.renews
                                    else ""
                                )
                            ),
                            fix=f"call {helper.name}(...) instead of fetch(...)",
                            snippet=line.strip()[:160],
                        )
                    )
                    break

    if is_session_story(story_text):
        already = {f.path for f in findings}
        for bypass in all_bypasses:
            if bypass.path in already:
                continue
            findings.append(
                Finding(
                    rule=RULE_STORY,
                    blocking=blocking,
                    path=bypass.path,
                    line=bypass.line,
                    message=(
                        f"this story is about the session or the token, and {bypass.path} still "
                        f"calls fetch() {bypass.calls} time(s) with its own authorisation"
                        f"{' beside calls of ' + helper.name if bypass.partial else ''} "
                        f"instead of {helper.name}, so those calls do not "
                        f"{'renew an expired token' if helper.renews else 'share the helper'}"
                    ),
                    fix=(
                        f"route its calls through {helper.name} ({helper.path}) instead of adding "
                        "a second mechanism"
                    ),
                )
            )
    return findings[:MAX_FINDINGS]


def findings_text(findings: Sequence[Finding]) -> str:
    lines = [
        f"{f.rule} {f.path}{':' + str(f.line) if f.line else ''} "
        f"[{'blocking' if f.blocking else 'advisory'}] {f.message}"
        + (f" | {f.snippet}" if f.snippet else "")
        for f in findings
    ]
    return "\n".join([*lines, f"{CHECK_NAME}: {len(findings)} finding(s)"])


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


def helper_bypass_check(
    *,
    base_branch: str | None,
    base_candidates: Sequence[str | None] = (),
    story_text: str = "",
    mode: GateMode | None = None,
):  # -> HostCheck | None (not imported: recording imports the checks' callers)
    """The CI host check, or ``None`` when the gate is off."""
    mode = mode if mode is not None else load_gate_mode("helper_bypass")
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
                CheckStatus.SKIPPED,
                required=False,
                started=started,
                clock=clock,
                reason="skipped: the checkout does not hold the commit the branch started from",
            ), []
        try:
            findings = analyse(repo, base, story_text=story_text, blocking=required)
        except (subprocess.SubprocessError, OSError) as exc:
            logger.exception("helper-bypass check could not run")
            return _result(
                CheckStatus.SKIPPED,
                required=False,
                started=started,
                clock=clock,
                reason=f"skipped: git could not compare the change ({type(exc).__name__})",
            ), []
        if not findings:
            return None  # nothing to say: the check adds no row to the CI result
        reason = f"{len(findings)} finding(s): " + ", ".join(sorted({f.rule for f in findings}))
        if not required:
            reason += " (advisory: reported, not blocking)"
        return (
            _result(
                CheckStatus.FAILED,
                required=required,
                started=started,
                clock=clock,
                stdout=findings_text(findings),
                reason=reason,
                failed=True,
            ),
            [f.as_dict() for f in findings],
        )

    return host_check
