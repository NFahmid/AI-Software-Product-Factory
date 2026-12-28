"""Assemble the Reviewer's context for one iteration from what is stored, plus the diff.

Reads only what a review needs: the engineering run of the iteration (for its identity, never
its content), the CI result of that run, the design it implemented, the story the design names,
a short reference to the original problem and the files attached to the request. Everything else (the Engineering Agent's own
record of what it did, audit events, other agents' output, earlier reviews, the rest of the
workflow) is never read, so it cannot leak into the prompt (NFR-07).

Fail closed: anything missing or inconsistent raises ``ReviewInputError`` with a category. In
particular the CI result must be the one that judged *this* engineering run, and the diff's head
must be the commit that run produced, so the Reviewer never reviews code CI did not check.

Like the rest of the artefact layer this does not commit.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.agents.reviewer.context import (
    PROBLEM_REQUEST_MAX_CHARS,
    ArtefactRef,
    ChangedFileText,
    CiInput,
    PreviousIssue,
    ProblemReference,
    ReviewContext,
    ReviewContextInputs,
    build_review_context,
    summarize_issue,
    summarize_problem,
)
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.factory_common.redaction import default_redactor
from gtaf_factory.integrations.gitlab.models import DiffResult
from gtaf_factory.orchestrator.artefacts.exceptions import ArtefactNotFoundError
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.attachments.service import AttachmentService, render_block
from gtaf_factory.orchestrator.ci.gate_guard import current_engineering_run
from gtaf_factory.orchestrator.repo_profile.context import pinned_context
from gtaf_factory.orchestrator.repo_profile.references import references_for
from gtaf_factory.orchestrator.review.diff import DiffSource, diff_input_from_result
from gtaf_factory.orchestrator.review.exceptions import ReviewFailureCategory, ReviewInputError
from gtaf_factory.orchestrator.review.gitlab_diff import DiffUnavailableError
from gtaf_factory.orchestrator.review.risks import build_risk_notes
from gtaf_factory.orchestrator.validation import validate_structure
from gtaf_factory.validation_engine.review import (
    CiResultNotFoundError,
    CiResultUnreadableError,
    get_ci_result_for_review,
)

# ``fail(message, category=...)``: builds the ``ReviewInputError`` to raise.
Fail = Callable[..., ReviewInputError]

# Design fields that only point at other artefacts: noise for the Reviewer.
_DESIGN_REFERENCE_FIELDS = ("source_story_id", "source_story_version", "source_artefact_ids")
#: The existing files the change should look like, shown to the Reviewer (characters).
REVIEW_REFERENCE_FILES_MAX_CHARS = 10_000


@dataclass(frozen=True, slots=True)
class AssembledReview:
    """The context plus the artefact versions it was built from (for persistence)."""

    context: ReviewContext
    story: Artefact
    design: Artefact
    engineering_run: Artefact
    ci_result: Artefact

    @property
    def parent_ids(self) -> list[uuid.UUID]:
        """story -> design -> engineering run -> ci_result, the order of the traceability chain."""
        return [
            self.story.artefact_id,
            self.design.artefact_id,
            self.engineering_run.artefact_id,
            self.ci_result.artefact_id,
        ]


class ReviewContextAssembler:
    def __init__(self, db: Session, diff_source: DiffSource, *, diff_budget_bytes: int) -> None:
        self._db = db
        self._artefacts = ArtefactService(db)
        self._diff_source = diff_source
        self._diff_budget_bytes = diff_budget_bytes

    def assemble(self, workflow_id: uuid.UUID, iteration: int | None = None) -> AssembledReview:
        def fail(
            message: str,
            category: ReviewFailureCategory = ReviewFailureCategory.INPUT_ARTEFACT_ERROR,
            **more: Any,
        ) -> ReviewInputError:
            return ReviewInputError(message, category, workflow_id, iteration, **more)

        run = current_engineering_run(self._artefacts, workflow_id, iteration)
        if run is None:
            raise fail("the workflow has no engineering run to review")
        iteration = run.content.get("iteration")
        if not isinstance(iteration, int) or isinstance(iteration, bool):
            raise fail("the engineering run records no valid iteration")

        ci_artefact, ci = self._ci_result(workflow_id, iteration, run, fail)
        design = self._design(workflow_id, run, fail)
        story = self._story(workflow_id, design, run, fail)
        diff = self._diff(workflow_id, run, fail)

        project_context = pinned_context(self._db, workflow_id, "reviewer")
        attached = AttachmentService(self._db).list_for_workflow(workflow_id)
        inputs = ReviewContextInputs(
            workflow_id=str(workflow_id),
            iteration=iteration,
            review_id=self._next_review_id(workflow_id),
            engineering_run=_ref("engineering_run", run),
            story_ref=_ref("story", story),
            story=story.content,
            design_ref=_ref("design", design),
            design={k: v for k, v in design.content.items() if k not in _DESIGN_REFERENCE_FIELDS},
            diff=diff_input_from_result(diff),
            ci=ci,
            problem=self._problem(workflow_id, story),
            **self._previous_review(workflow_id, iteration),
            project_context=project_context,
            full_files=self._full_files(diff),
            correction_files=(
                tuple(str(p) for p in run.content.get("changed_files") or [])
                if iteration >= 2
                else ()
            ),
            reference_files=references_for(
                self._db,
                workflow_id,
                story.content,
                design.content,
                REVIEW_REFERENCE_FILES_MAX_CHARS,
            ).text,
            risk_notes=build_risk_notes(
                story.content,
                run.content.get("impact") if isinstance(run.content.get("impact"), dict) else None,
                [(f.path, f.patch) for f in diff.files if f.patch],
                (project_context.data.get("toolchain") if project_context else None),
            ),
            attachments=render_block(attached),
            attachment_files=tuple(
                {"filename": a.filename, "purpose": a.purpose, "sha256": a.sha256} for a in attached
            ),
        )
        context = build_review_context(inputs, diff_budget_bytes=self._diff_budget_bytes)
        return AssembledReview(
            context=context,
            story=story,
            design=design,
            engineering_run=run,
            ci_result=ci_artefact,
        )

    # -- inputs ------------------------------------------------------------------------

    def _ci_result(
        self, workflow_id: uuid.UUID, iteration: int, run: Artefact, fail: Fail
    ) -> tuple[Artefact, CiInput]:
        try:
            review = get_ci_result_for_review(self._db, workflow_id, iteration=iteration)
        except CiResultNotFoundError:
            raise fail(f"no CI result is recorded for iteration {iteration}") from None
        except CiResultUnreadableError as exc:
            raise fail(str(exc)) from None
        if (
            review.source_engineering_run_id != run.artefact_id
            or review.source_engineering_run_version != run.version
        ):
            raise fail(
                "the CI result judged a different engineering run than the one being reviewed"
            )
        artefact = self._artefacts.get_version(review.artefact_id, review.artefact_version)
        failed = tuple(c.name for c in review.summary.failed_required)
        return artefact, CiInput(
            artefact_id=str(review.artefact_id),
            version=review.artefact_version,
            iteration=review.iteration,
            status=review.status.value,
            passed=review.passed,
            headline=review.summary.headline,
            text=review.text,
            failed_required=failed,
            content_hash=artefact.content_hash,
            checks=tuple(
                (str(c["name"]), str(c["status"]), bool(c["required"]))
                for c in artefact.content.get("checks", [])
            ),
        )

    def _design(self, workflow_id: uuid.UUID, run: Artefact, fail: Fail) -> Artefact:
        trace = run.content.get("traceability")
        named = trace.get("design_artefact_id") if isinstance(trace, dict) else None
        if named is None:
            named = next(
                (p for p in (run.parent_ids or []) if self._type_of(p) is ArtefactType.DESIGN),
                None,
            )
        if named is None:
            rows = [
                a
                for a in self._artefacts.get_for_workflow(workflow_id)
                if a.type is ArtefactType.DESIGN
            ]
            if not rows:
                raise fail("the workflow has no design to review against")
            named = max(rows, key=lambda a: (a.created_at, a.version)).artefact_id
        design = self._fetch(workflow_id, named, ArtefactType.DESIGN, fail)
        result, _ = validate_structure(ArtefactType.DESIGN, design.content)
        if not result.valid:
            raise fail("the design fails schema validation")
        return design

    def _story(
        self, workflow_id: uuid.UUID, design: Artefact, run: Artefact, fail: Fail
    ) -> Artefact:
        story_id = design.content.get("source_story_id")
        trace = run.content.get("traceability")
        run_story = trace.get("story_artefact_id") if isinstance(trace, dict) else None
        if run_story is not None and str(run_story) != str(story_id):
            raise fail("the engineering run and the design name different stories")
        story = self._fetch(workflow_id, story_id, ArtefactType.USER_STORY, fail)
        result, _ = validate_structure(ArtefactType.USER_STORY, story.content)
        if not result.valid:
            raise fail("the user story fails schema validation")
        return story

    def _diff(self, workflow_id: uuid.UUID, run: Artefact, fail: Fail) -> DiffResult:
        try:
            diff = self._diff_source.get_diff(workflow_id, run, self._diff_budget_bytes)
        except DiffUnavailableError as exc:
            raise fail(
                default_redactor.redact(f"the diff could not be retrieved: {exc}"),
                ReviewFailureCategory.DIFF_UNAVAILABLE,
                retryable=exc.retryable,
                reason=exc.reason.value,
                details=default_redactor.redact_obj(dict(exc.details)),
            ) from exc
        except Exception as exc:  # noqa: BLE001 - any source failure means no diff, so no review
            raise fail(
                default_redactor.redact(f"the diff could not be retrieved: {type(exc).__name__}"),
                ReviewFailureCategory.DIFF_UNAVAILABLE,
                details={
                    "exception": type(exc).__name__,
                    "message": default_redactor.redact(str(exc))[:500],
                },
            ) from exc
        commit = run.content.get("commit_sha")
        if commit and diff.head_sha != commit:
            raise fail(
                "the diff is not of the engineering run's commit "
                f"(diff head {diff.head_sha[:12]}, run commit {str(commit)[:12]})",
                ReviewFailureCategory.DIFF_UNAVAILABLE,
            )
        return diff

    def _problem(self, workflow_id: uuid.UUID, story: Artefact) -> ProblemReference | None:
        """The original problem: the story's cited research artefact, else the workflow's first."""
        candidates: list[Artefact] = []
        for raw in story.content.get("source_research_ids") or []:
            try:
                candidates.append(self._artefacts.get_latest_version(uuid.UUID(str(raw))))
            except (ValueError, ArtefactNotFoundError):
                continue
        if not candidates:
            candidates = sorted(
                (
                    a
                    for a in self._artefacts.get_for_workflow(workflow_id)
                    if a.type is ArtefactType.RESEARCH
                ),
                key=lambda a: a.created_at,
            )
        research = next(
            (
                self._artefacts.get_latest_version(a.artefact_id)
                for a in candidates
                if a.workflow_id == workflow_id and a.type is ArtefactType.RESEARCH
            ),
            None,
        )
        if research is None:
            return None
        return ProblemReference(
            ref=_ref("problem", research),
            summary=summarize_problem(_problem_text(research), PROBLEM_REQUEST_MAX_CHARS),
        )

    def _previous_review(self, workflow_id: uuid.UUID, iteration: int) -> dict[str, Any]:
        """The blocking issues of the review of an earlier iteration (the latest one), if any.

        Only the Reviewer's own structured findings, shortened. A review of the same iteration
        (a repeated review) is not "previous". Reviews of both schema versions are read.
        """
        best: tuple[tuple[int, Any, int], Artefact] | None = None
        for row in self._artefacts.get_for_workflow(workflow_id):
            if row.type is not ArtefactType.REVIEW_REPORT:
                continue
            reviewed = self._iteration_of_run(row.content.get("source_engineering_run_id"))
            if reviewed is None or reviewed >= iteration:
                continue
            key = (reviewed, row.created_at, row.version)
            if best is None or key > best[0]:
                best = (key, row)
        if best is None:
            return {}
        review = best[1]
        blocking = tuple(
            _previous_issue(n, entry)
            for n, entry in enumerate(review.content.get("blocking_issues") or [], start=1)
        )
        # Criteria judged not met and blocking test gaps are carried too: only blocking issues
        # used to be, so a criterion that was ``not_met`` in one round could be marked met in the
        # next without the reviewer saying what changed.
        seen = {i.id for i in blocking}
        issues = blocking + tuple(i for i in _previous_unmet(review.content) if i.id not in seen)
        if not issues:
            return {}
        return {
            "previous_review": _ref("previous_review", review),
            "previous_review_id": str(review.content.get("review_id") or "") or None,
            "previous_issues": issues,
        }

    def _full_files(self, diff: DiffResult) -> tuple[ChangedFileText, ...]:
        """The changed files' full text, when the diff source kept it (the GitLab one does)."""
        files_for = getattr(self._diff_source, "files_for", None)
        if files_for is None:
            return ()
        return tuple(files_for(diff.head_sha))

    def _iteration_of_run(self, run_id: Any) -> int | None:
        try:
            run = self._artefacts.get_latest_version(uuid.UUID(str(run_id)))
        except (ValueError, ArtefactNotFoundError):
            return None
        value = run.content.get("iteration")
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    # -- helpers -----------------------------------------------------------------------

    def _next_review_id(self, workflow_id: uuid.UUID) -> str:
        existing = [
            a
            for a in self._artefacts.get_for_workflow(workflow_id)
            if a.type is ArtefactType.REVIEW_REPORT
        ]
        return f"REV-{len(existing) + 1:03d}"

    def _type_of(self, artefact_id: Any) -> ArtefactType | None:
        try:
            return self._artefacts.get_latest_version(uuid.UUID(str(artefact_id))).type
        except (ValueError, ArtefactNotFoundError):
            return None

    def _fetch(
        self, workflow_id: uuid.UUID, artefact_id: Any, expected: ArtefactType, fail: Fail
    ) -> Artefact:
        try:
            artefact = self._artefacts.get_latest_version(uuid.UUID(str(artefact_id)))
        except (ValueError, ArtefactNotFoundError):
            raise fail(f"{expected.value} artefact '{artefact_id}' was not found") from None
        if artefact.workflow_id != workflow_id:
            raise fail(f"{expected.value} artefact '{artefact_id}' belongs to another workflow")
        if artefact.type is not expected:
            raise fail(
                f"artefact '{artefact_id}' is a {artefact.type.value}, not a {expected.value}"
            )
        return artefact


def _ref(role: str, artefact: Artefact) -> ArtefactRef:
    return ArtefactRef(role, str(artefact.artefact_id), artefact.version, artefact.content_hash)


def _previous_issue(position: int, entry: Any) -> PreviousIssue:
    """A blocking issue of a review/2 (structured) or review/1 (a plain string)."""
    if isinstance(entry, dict):
        where = f"{entry['location']}: " if entry.get("location") else ""
        fix = f" Suggested fix: {entry['suggested_fix']}" if entry.get("suggested_fix") else ""
        return PreviousIssue(
            id=str(entry.get("id") or f"V1-{position}"),
            description=summarize_issue(f"{where}{entry.get('description') or ''}{fix}"),
        )
    return PreviousIssue(id=f"V1-{position}", description=summarize_issue(str(entry)))


def _previous_unmet(content: Any) -> tuple[PreviousIssue, ...]:
    """The criteria a review judged ``not_met`` and its blocking test gaps, as issues to re-check.

    Read from a review/2 report's ``criteria_results`` and ``test_gaps``; a report without them
    (a review/1) carries nothing. ``status`` stays ``unknown``: the Reviewer decides from the diff.
    """
    if not isinstance(content, dict):
        return ()
    carried: list[PreviousIssue] = []
    for result in content.get("criteria_results") or []:
        if isinstance(result, dict) and result.get("verdict") == "not_met":
            carried.append(
                PreviousIssue(
                    id=str(result.get("criterion_id") or ""),
                    description=summarize_issue(
                        f"criterion was not met: {result.get('evidence') or ''}"
                    ),
                )
            )
    for gap in content.get("test_gaps") or []:
        if isinstance(gap, dict) and gap.get("blocking"):
            where = f" ({gap['criterion_id']})" if gap.get("criterion_id") else ""
            carried.append(
                PreviousIssue(
                    id=str(gap.get("id") or ""),
                    description=summarize_issue(
                        f"missing test{where}: {gap.get('behaviour') or ''}"
                    ),
                )
            )
    return tuple(i for i in carried if i.id)


def _problem_text(research: Artefact) -> str:
    content = research.content
    if isinstance(content.get("problem"), str):  # a full Research artefact
        return str(content["problem"])
    title = str(content.get("title") or "").strip()  # the workflow's problem statement
    description = str(content.get("description") or "").strip()
    return f"{title}: {description}" if title and description else title or description


__all__ = ["AssembledReview", "ReviewContextAssembler"]
