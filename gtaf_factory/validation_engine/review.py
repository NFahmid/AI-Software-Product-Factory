"""Reviewer access: the latest (or a given iteration's) CI result as a short, citable summary.

The Reviewer must never parse raw logs. ``get_ci_result_for_review`` reads the stored
``CI_RESULT`` artefact and returns a compact view: the overall verdict, each failed required check
with its category and reason, and only the *tail* of its output (the end of a log is where a
failure is explained). Everything is taken from the already capped and redacted artefact content,
so nothing here can reintroduce a secret or a huge log.

``artefact_id`` is the CI result's lineage ID: the Reviewer's output cites it, and together with
``artefact_version`` it identifies the exact record. Plain function; no agent, prompt or LLM here.
"""

from __future__ import annotations

import uuid

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.schemas.ci_result import (
    UI_CHECK_NAME,
    VISUAL_CHECK_NAME,
    CheckKind,
    CheckOutcome,
    CheckStatus,
    CiFailureCategory,
    CiResultArtefact,
    LogExcerpt,
    RunStatus,
    UiFinding,
)
from gtaf_factory.validation_engine.baseline import describe

# What a failed required check contributes to the summary, per stream.
TAIL_MAX_LINES = 30
TAIL_MAX_CHARS = 1_500
CUT_MARKER = "[...]"


class CiResultNotFoundError(Exception):
    """No CI result has been recorded for this workflow (or for the requested iteration)."""

    def __init__(self, workflow_id: uuid.UUID, iteration: int | None = None) -> None:
        self.workflow_id = workflow_id
        self.iteration = iteration
        where = "" if iteration is None else f" for iteration {iteration}"
        super().__init__(f"No CI result recorded for workflow {workflow_id}{where}")


class CiResultUnreadableError(Exception):
    """The stored CI result does not match its schema (should be impossible: it is validated)."""


class _View(BaseModel):
    model_config = ConfigDict(frozen=True)


class FailedCheck(_View):
    name: str
    kind: CheckKind
    required: bool
    status: CheckStatus
    exit_code: int | None
    failure_category: CiFailureCategory | None
    failure_reason: str | None
    stderr_tail: str = ""
    stdout_tail: str = ""
    # True when the stored excerpt was itself capped: the tail may not be the very end of the log.
    output_truncated: bool = False
    # Optional checks: whether it also fails on the base commit (None: not known).
    fails_on_base: bool | None = None
    base_commit: str | None = None


class CiReviewSummary(_View):
    status: RunStatus
    # False when a check could not be run at all (status "error"): the code was not judged.
    judged: bool
    headline: str
    total_checks: int
    passed_checks: int
    failed_required: list[FailedCheck]
    failed_optional: list[FailedCheck]
    skipped: list[str]


class CiResultForReview(_View):
    artefact_id: uuid.UUID  # lineage ID: cite this
    artefact_version: int
    workflow_id: uuid.UUID
    iteration: int
    run_id: str
    status: RunStatus
    passed: bool
    source_engineering_run_id: uuid.UUID
    source_engineering_run_version: int
    full_logs_artefact_id: uuid.UUID | None
    summary: CiReviewSummary
    text: str  # the summary rendered as plain text, ready to put in a prompt
    #: UI consistency findings (blocking first), as stored.
    ui_findings: list[UiFinding] = []


def get_ci_result_for_review(
    db: Session, workflow_id: uuid.UUID, iteration: int | None = None
) -> CiResultForReview:
    """The latest CI result of ``workflow_id``, or the latest one recorded for ``iteration``.

    A re-run of the same iteration is a newer version, so the newest wins. Raises
    ``CiResultNotFoundError`` when there is nothing to return.
    """
    artefacts = ArtefactService(db)
    candidates = [
        a for a in artefacts.get_for_workflow(workflow_id) if a.type is ArtefactType.CI_RESULT
    ]
    if iteration is not None:
        candidates = [a for a in candidates if a.content.get("iteration") == iteration]
    if not candidates:
        raise CiResultNotFoundError(workflow_id, iteration)
    latest = max(candidates, key=lambda a: (a.version, a.created_at))
    return _view(latest)


FEEDBACK_TAIL_LINES = 8
FEEDBACK_TAIL_CHARS = 380


def ci_feedback_lines(review: CiResultForReview) -> list[str]:
    """One short line per failed required check, for the next Engineering run.

    Built from the review summary (never the full logs): the check, its category and reason, and
    the last few lines of its output on one line. Empty unless the code was judged and failed:
    a run the sandbox could not execute (status ``error``) says nothing Engineering can act on.
    Each line stays well under the engineer context's per-item limit of 600 characters.
    """
    if review.status is not RunStatus.FAILED:
        return []
    lines = []
    for check in review.summary.failed_required:
        if check.name in _FINDING_PREFIX and review.ui_findings:
            prefix = _FINDING_PREFIX[check.name]
            mine = [f for f in review.ui_findings if f.rule.startswith(prefix)]
            if mine:
                lines.extend(ui_feedback_lines(mine, check.name))
                continue
        category = check.failure_category.value if check.failure_category else "?"
        head = f"{check.name} [{category}]"
        if check.failure_reason:
            head += f" {check.failure_reason[:160]}"
        output = check.stderr_tail or check.stdout_tail
        shown = [ln.strip() for ln in output.splitlines() if ln.strip() not in ("", CUT_MARKER)]
        tail = " / ".join(shown[-FEEDBACK_TAIL_LINES:])[-FEEDBACK_TAIL_CHARS:]
        lines.append(f"{head} | output tail: {tail}" if tail else head)
    return lines


UI_FEEDBACK_MAX = 15
UI_FINDINGS_IN_TEXT = 12


#: Which findings belong to which host check.
_FINDING_PREFIX = {
    UI_CHECK_NAME: "UI-",
    VISUAL_CHECK_NAME: "VIS-",
    "helper-bypass": "HB-",
    "access-probe": "AP-",
}


def ui_feedback_lines(findings: list[UiFinding], check: str = UI_CHECK_NAME) -> list[str]:
    """One line per blocking UI finding (rule, place, problem, the project's fix), capped."""
    lines = []
    for f in [f for f in findings if f.blocking][:UI_FEEDBACK_MAX]:
        place = f"{f.path}:{f.line}" if f.line else f.path
        text = f"{check} {f.rule} {place}: {f.message} Fix: {f.fix}"
        lines.append(text if len(text) <= 590 else text[:587] + "...")
    advisory = sum(1 for f in findings if not f.blocking)
    if advisory and lines and check == UI_CHECK_NAME:
        lines.append(
            f"{UI_CHECK_NAME}: {advisory} advisory finding(s) as well; run "
            "`python .git/ai-factory/ui_check.py --all` to see them."
        )
    return lines


def _view(artefact: Artefact) -> CiResultForReview:
    try:
        content = CiResultArtefact.model_validate(artefact.content)
    except ValidationError as exc:
        raise CiResultUnreadableError(
            f"CI result {artefact.artefact_id} v{artefact.version} does not match its schema"
        ) from exc
    summary = _summary(content)
    return CiResultForReview(
        artefact_id=artefact.artefact_id,
        artefact_version=artefact.version,
        workflow_id=artefact.workflow_id,
        iteration=content.iteration,
        run_id=content.run_id,
        status=content.status,
        passed=content.status is RunStatus.PASSED,
        source_engineering_run_id=uuid.UUID(content.source_engineering_run_id),
        source_engineering_run_version=content.source_engineering_run_version,
        full_logs_artefact_id=(
            uuid.UUID(content.full_logs_artefact_id) if content.full_logs_artefact_id else None
        ),
        summary=summary,
        text=_render(summary, content, artefact),
        ui_findings=list(content.ui_findings),
    )


def _summary(content: CiResultArtefact) -> CiReviewSummary:
    failed_required = [
        _failed(c, with_output=True)
        for c in content.checks
        if c.required and c.status is not CheckStatus.PASSED and c.status is not CheckStatus.SKIPPED
    ]
    failed_optional = [
        _failed(c, with_output=False)
        for c in content.checks
        if not c.required and c.status not in (CheckStatus.PASSED, CheckStatus.SKIPPED)
    ]
    skipped = [c.name for c in content.checks if c.status is CheckStatus.SKIPPED]
    return CiReviewSummary(
        status=content.status,
        judged=content.status is not RunStatus.ERROR,
        headline=_headline(content, failed_required),
        total_checks=content.counts.total,
        passed_checks=content.counts.passed,
        failed_required=failed_required,
        failed_optional=failed_optional,
        skipped=skipped,
    )


def _headline(content: CiResultArtefact, failed_required: list[FailedCheck]) -> str:
    required = len(content.required_checks)
    if content.status is RunStatus.PASSED:
        return f"CI PASSED: all {required} required checks passed"
    names = ", ".join(c.name for c in failed_required) or "none"
    if content.status is RunStatus.ERROR:
        what = (
            "the device-test backend was unavailable"
            if all(
                c.failure_category is CiFailureCategory.BACKEND_UNAVAILABLE
                for c in content.checks
                if c.status is CheckStatus.ERROR
            )
            else "the sandbox failed"
        )
        return f"CI COULD NOT RUN: {what}, so the code was not judged (affected: {names})"
    not_run = [
        n for n in content.failed_required_checks if n not in {c.name for c in failed_required}
    ]
    extra = f"; not run: {', '.join(not_run)}" if not_run else ""
    return (
        f"CI FAILED: {len(content.failed_required_checks)} of {required} required checks "
        f"did not pass ({names}{extra})"
    )


def _failed(check: CheckOutcome, *, with_output: bool) -> FailedCheck:
    stderr = _tail(check.stderr) if with_output else ""
    stdout = _tail(check.stdout) if with_output else ""
    return FailedCheck(
        name=check.name,
        kind=check.kind,
        required=check.required,
        status=check.status,
        exit_code=check.exit_code,
        failure_category=check.failure_category,
        failure_reason=check.failure_reason,
        stderr_tail=stderr,
        stdout_tail=stdout,
        output_truncated=with_output and (check.stderr.truncated or check.stdout.truncated),
        fails_on_base=check.fails_on_base,
        base_commit=check.base_commit,
    )


def _optional_note(check: FailedCheck) -> str:
    note = f"{check.name}: {check.failure_reason}"
    known = describe(check.fails_on_base, check.base_commit)
    return f"{note} [{known}]" if known else note


def _tail(excerpt: LogExcerpt) -> str:
    """The last lines of a stored excerpt, within the line and character budget."""
    text = excerpt.text.strip("\n")
    if not text.strip():
        return ""
    lines = text.splitlines()
    cut = len(lines) > TAIL_MAX_LINES
    tail = "\n".join(lines[-TAIL_MAX_LINES:])
    if len(tail) > TAIL_MAX_CHARS:
        tail = tail[-TAIL_MAX_CHARS:]
        tail = tail[tail.find("\n") + 1 :] if "\n" in tail else tail
        cut = True
    return f"{CUT_MARKER}\n{tail}" if cut else tail


def _render(summary: CiReviewSummary, content: CiResultArtefact, artefact: Artefact) -> str:
    lines = [
        f"CI result {artefact.artefact_id} (version {artefact.version}), "
        f"iteration {content.iteration}, run {content.run_id}",
        summary.headline,
    ]
    for check in summary.failed_required:
        lines.append(
            f"- {check.name} [{check.kind.value}] {check.status.value}",
        )
        if check.failure_category:
            lines.append(f"  category: {check.failure_category.value}")
        if check.failure_reason:
            lines.append(f"  reason: {check.failure_reason}")
        if check.exit_code is not None:
            lines.append(f"  exit code: {check.exit_code}")
        for label, tail in (("stderr", check.stderr_tail), ("stdout", check.stdout_tail)):
            if tail:
                body = tail.replace("\n", "\n    ")
                lines.append(f"  {label} (tail):\n    {body}")
    if summary.failed_optional:
        lines.append(
            "Optional checks that failed (not blocking): "
            + "; ".join(_optional_note(c) for c in summary.failed_optional)
        )
    if summary.skipped:
        lines.append(f"Skipped: {', '.join(summary.skipped)}")
    if content.ui_findings:
        lines.append(
            f"UI consistency findings ({UI_CHECK_NAME}, deterministic; blocking ones fail CI, "
            "advisory ones are for the review to weigh):"
        )
        for f in content.ui_findings[:UI_FINDINGS_IN_TEXT]:
            kind = "BLOCKING" if f.blocking else "advisory"
            lines.append(f"- {f.rule} [{kind}] {f.path}:{f.line}: {f.message} Fix: {f.fix}")
    return "\n".join(lines)
