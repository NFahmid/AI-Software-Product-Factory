"""Gather what the Draft merge request is built from, from stored artefacts only.

``load_inputs`` finds the story, design, current engineering run, its CI result and its review;
``description_data`` turns them into the plain ``MrDescriptionData`` that the pure generator in
``gtaf_factory.orchestrator.merge_request.description`` formats. Nothing is generated and no model is called.
A missing or unreadable input is a ``MergeRequestError`` (``INPUT_ARTEFACT_ERROR``).

The review is the latest ``REVIEW_REPORT`` of the *current* engineering run (same run id and
version); the CI result is the one the CI gate would judge (``ci_result_for_iteration``). Files
attached to the request are named in the description; a mockup that no visual check compared with
the screens of this iteration is listed under what was not verified.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from gtaf_factory.database.models.agent_execution import AgentExecution, AgentExecutionStatus
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.repo_profile import RepoProfile
from gtaf_factory.database.models.workflow_attachment import AttachmentKind, AttachmentPurpose
from gtaf_factory.orchestrator.artefacts.exceptions import ArtefactNotFoundError
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.attachments.service import AttachmentService
from gtaf_factory.orchestrator.ci.gate_guard import ci_result_for_iteration, current_engineering_run
from gtaf_factory.orchestrator.design.markdown import render_design_markdown
from gtaf_factory.orchestrator.merge_request.description import (
    AttachmentInfo,
    CheckInfo,
    CriterionInfo,
    FileChange,
    IssueInfo,
    IterationData,
    MrDescriptionData,
    ProjectPipelineInfo,
    ScenarioInfo,
    TestRunInfo,
)
from gtaf_factory.orchestrator.merge_request.documents import render_review_markdown
from gtaf_factory.orchestrator.merge_request.exceptions import MergeRequestError, MrFailureCategory
from gtaf_factory.orchestrator.traceability.references import TraceReferences
from gtaf_factory.schemas.visual_review import MOCKUP_PURPOSE


@dataclass(frozen=True)
class MrInputs:
    workflow_id: uuid.UUID
    story: Artefact
    design: Artefact
    run: Artefact
    ci: Artefact
    review: Artefact | None
    #: True when ``review`` is of ``run`` at its current version.
    review_covers_run: bool
    #: The files attached to the request.
    attachments: tuple[AttachmentInfo, ...] = ()
    #: Attached mockup images that were not compared with the screens of this iteration.
    uncompared_mockups: tuple[str, ...] = ()


def _bad(message: str) -> MergeRequestError:
    return MergeRequestError(MrFailureCategory.INPUT_ARTEFACT_ERROR, message)


def _lineage(artefacts: ArtefactService, raw: object, what: str) -> Artefact:
    try:
        lineage_id = uuid.UUID(str(raw))
    except (ValueError, TypeError):
        raise _bad(f"the engineering run names no valid {what} artefact") from None
    try:
        return artefacts.get_latest_version(lineage_id)
    except ArtefactNotFoundError:
        raise _bad(f"the {what} artefact {lineage_id} is not stored") from None


def latest_review_for_run(
    artefacts: ArtefactService, workflow_id: uuid.UUID, run: Artefact
) -> tuple[Artefact | None, bool]:
    """The latest review of ``run``'s lineage, and whether it is of ``run``'s current version.

    Only ``review/2`` content names the run it reviewed; with none of the current run the latest
    review of any run is returned with ``False`` so the gate can say why it does not count.
    """
    reviews = [
        a for a in artefacts.get_for_workflow(workflow_id) if a.type is ArtefactType.REVIEW_REPORT
    ]
    if not reviews:
        return None, False
    mine = [
        a
        for a in reviews
        if a.content.get("source_engineering_run_id") == str(run.artefact_id)
        and a.content.get("source_engineering_run_version") == run.version
    ]
    chosen = max(mine or reviews, key=lambda a: (a.created_at, a.version))
    return chosen, bool(mine)


def load_inputs(db: Session, workflow_id: uuid.UUID) -> MrInputs:
    artefacts = ArtefactService(db)
    run = current_engineering_run(artefacts, workflow_id)
    if run is None:
        raise _bad("the workflow has no engineering run")
    trace = run.content.get("traceability") or {}
    story = _lineage(artefacts, trace.get("story_artefact_id"), "story")
    design = _lineage(artefacts, trace.get("design_artefact_id"), "design")
    iteration = run.content.get("iteration")
    ci = ci_result_for_iteration(
        artefacts, workflow_id, iteration if isinstance(iteration, int) else 0
    )
    if ci is None:
        raise _bad("the workflow has no CI result")
    review, covers = latest_review_for_run(artefacts, workflow_id, run)
    attached = AttachmentService(db).list_for_workflow(workflow_id)
    mockups = [
        a.filename
        for a in attached
        if a.kind == AttachmentKind.IMAGE.value and a.purpose == AttachmentPurpose.MOCKUP.value
    ]
    compared = _compared_mockups(db, workflow_id, iteration) if mockups else set()

    return MrInputs(
        workflow_id=workflow_id,
        story=story,
        design=design,
        run=run,
        ci=ci,
        review=review,
        review_covers_run=covers,
        attachments=tuple(AttachmentInfo(a.filename, a.purpose, a.sha256) for a in attached),
        uncompared_mockups=tuple(name for name in mockups if name not in compared),
    )


def _compared_mockups(db: Session, workflow_id: uuid.UUID, iteration: object) -> set[str]:
    """The mockups the visual check compared with the screens of ``iteration``."""
    rows = db.scalars(
        select(AgentExecution).where(
            AgentExecution.workflow_id == workflow_id,
            AgentExecution.status == AgentExecutionStatus.SUCCEEDED,
        )
    )
    return {
        str(name)
        for row in rows
        if (metadata := row.run_metadata or {}).get("purpose") == MOCKUP_PURPOSE
        and metadata.get("iteration") == iteration
        for name in metadata.get("mockups") or []
    }


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _float(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _issues(raw: Any) -> list[IssueInfo]:
    out: list[IssueInfo] = []
    for item in raw or []:
        if isinstance(item, str):  # review/1: plain strings
            out.append(IssueInfo(description=item))
        elif isinstance(item, dict):
            out.append(
                IssueInfo(
                    description=str(item.get("description", "")),
                    id=item.get("id"),
                    category=item.get("category"),
                    severity=item.get("severity"),
                )
            )
    return out


def _criteria(raw: Any) -> list[CriterionInfo]:
    return [
        CriterionInfo(
            criterion_id=str(c.get("criterion_id", "")),
            verdict=str(c.get("verdict", "")),
            evidence=str(c.get("evidence", "")),
        )
        for c in raw or []
        if isinstance(c, dict)
    ]


def _design_document(inputs: MrInputs) -> str:
    """The design as the markdown file the Engineering Agent and the design gate show. A design
    that cannot be rendered leaves the description without the document, not without a draft MR."""
    try:
        return render_design_markdown(
            inputs.design.content, inputs.story.content, inputs.design.version
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return ""


def _review_document(inputs: MrInputs) -> str:
    if inputs.review is None:
        return ""
    return render_review_markdown(inputs.review.content, inputs.review.version)


def _changed_files(run: dict[str, Any]) -> list[FileChange]:
    """The branch's whole change against its base (``diff_files``), marking the files the last
    iteration touched (``changed_files``).

    The description used to list only ``changed_files``, so after a correction it showed the last
    iteration's two files and "+102" for an MR of six files and "+202" (audit of six
    Flutter merge requests). An older run without ``diff_files`` falls back to its ``changed_files``.
    """
    this_iteration = {str(p) for p in run.get("changed_files") or []}
    diff_files = [f for f in run.get("diff_files") or [] if isinstance(f, dict) and f.get("path")]
    if not diff_files:
        return [FileChange(path=p, this_iteration=True) for p in sorted(this_iteration)]
    return [
        FileChange(
            path=str(f["path"]),
            status=f.get("status"),
            additions=_int(f.get("additions")),
            deletions=_int(f.get("deletions")),
            this_iteration=str(f["path"]) in this_iteration,
        )
        for f in diff_files
    ]


_KINDS_THAT_RUN_THE_APP = frozenset({"runtime", "e2e", "integration"})


NO_BUILD = "No build of the deliverable was made (no build check passed)."
BUILD_FAILED = (
    "The build check failed. It is optional here, so it did not stop the change, but nothing shows "
    "that this change builds. Build it before you merge."
)


def build_status(ci: dict[str, Any]) -> str:
    """``passed``, ``failed`` or ``not_run``: what the build check of this change showed."""
    found = {
        str(c.get("status"))
        for c in ci.get("checks") or []
        if isinstance(c, dict) and str(c.get("kind") or "").lower() == "build"
    }
    if "passed" in found:
        return "passed"
    return "failed" if found & {"failed", "timed_out", "error"} else "not_run"


def not_verified(ci: dict[str, Any], pipeline: ProjectPipelineInfo | None) -> list[str]:
    """What no check covered, so a reader does not take "checks passed" for more than it is."""
    checks = [c for c in ci.get("checks") or [] if isinstance(c, dict)]
    kinds = {str(c.get("kind") or "").lower() for c in checks if c.get("status") == "passed"}
    out: list[str] = []
    if "test" not in kinds:
        out.append("No automated test suite passed in the factory checks.")
    if not kinds & _KINDS_THAT_RUN_THE_APP:
        out.append(
            "The application was not started or exercised end to end by the factory: "
            "no runtime, end-to-end or integration check ran."
        )
    if "build" not in kinds:
        out.append(BUILD_FAILED if build_status(ci) == "failed" else NO_BUILD)
    if pipeline is None or pipeline.status == "not_read":
        out.append("The project's own GitLab pipeline was not read.")
    elif pipeline.status == "not_found":
        out.append("GitLab ran no pipeline for this branch.")
    elif pipeline.status != "success":
        out.append(f"The project's own GitLab pipeline has not passed (status: {pipeline.status}).")
    return out


def _mockups_not_verified(names: tuple[str, ...]) -> list[str]:
    if not names:
        return []
    return [f"Not compared with the built screens: the attached mockup(s) {', '.join(names)}."]


def description_data(
    inputs: MrInputs,
    references: TraceReferences,
    project_pipeline: ProjectPipelineInfo | None = None,
) -> MrDescriptionData:
    """The description's data. The identifiers in its Traceability section come from
    ``references`` (the traceability service's chain), the same source the trace API reads, never
    from ids copied out of artefact content. ``project_pipeline`` is the project's own GitLab CI,
    read by the caller (``None``: not read)."""
    story = inputs.story.content
    design = inputs.design.content
    run = inputs.run.content
    ci = inputs.ci.content
    review = inputs.review.content if inputs.review is not None else {}
    last = references.iterations[-1] if references.iterations else None

    post = run.get("post_run_tests") or None
    test_run = (
        TestRunInfo(
            status=post.get("status"),
            passed=post.get("passed") if isinstance(post.get("passed"), bool) else None,
            tests_passed=_int(post.get("tests_passed")),
            tests_failed=_int(post.get("tests_failed")),
            tests_errors=_int(post.get("tests_errors")),
            duration_seconds=_float(post.get("duration_seconds")),
        )
        if isinstance(post, dict)
        else None
    )
    files = _changed_files(run)
    checks = [
        CheckInfo(
            name=str(c.get("name", "")),
            status=str(c.get("status", "")),
            required=bool(c.get("required", True)),
            duration_seconds=_float(c.get("duration_seconds")),
        )
        for c in ci.get("checks") or []
        if isinstance(c, dict)
    ]
    scenarios = [
        ScenarioInfo(str(s.get("scenario_id", "")), str(s.get("description", "")))
        for s in design.get("test_scenarios") or []
        if isinstance(s, dict)
    ]
    return MrDescriptionData(
        approved_risky_changes=[
            f"{i.get('path')}: {i.get('detail')}"
            for i in run.get("risky_changes") or []
            if isinstance(i, dict)
        ],
        story_id=str(story.get("story_id", "")),
        story_title=str(story.get("title", "")),
        as_a=str(story.get("as_a", "")),
        i_want=str(story.get("i_want", "")),
        so_that=str(story.get("so_that", "")),
        acceptance_criteria=[str(c) for c in story.get("acceptance_criteria") or []],
        attachments=inputs.attachments,
        design_id=str(design.get("design_id", "")),
        design_overview=str(design.get("feature_overview", "")),
        test_scenarios=scenarios,
        branch=str(run.get("branch") or ""),
        commit_sha=str(run.get("commit_sha") or ""),
        iteration=_int(run.get("iteration")),
        changed_files=files,
        test_run=test_run,
        checks=checks,
        review_label=str(review.get("review_id", "")),
        review_decision=str(review.get("decision", "")),
        review_summary=str(review.get("summary", "")),
        non_blocking_issues=_issues(review.get("non_blocking_issues")),
        review_criteria=_criteria(review.get("criteria_results")),
        design_document=_design_document(inputs),
        review_document=_review_document(inputs),
        research_ids=references.research,
        opportunity=references.opportunity,
        story_artefact=references.story,
        design_artefact=references.design,
        engineering_run=last.engineering_run if last else "",
        ci_result=(last.ci_result or "") if last else "",
        review_artefact=(last.review or "") if last else "",
        iterations=[
            IterationData(
                iteration=it.iteration,
                engineering_run=it.engineering_run,
                commit_sha=it.commit_sha,
                ci_result=it.ci_result,
                review=it.review,
                review_decision=it.review_decision,
            )
            for it in references.iterations
        ],
        workflow_id=str(inputs.workflow_id),
        extra_trace=_profile_trace(inputs),
        project_pipeline=project_pipeline,
        build=build_status(ci),
        not_verified=[
            *not_verified(ci, project_pipeline),
            *_mockups_not_verified(inputs.uncompared_mockups),
        ],
    )


def _profile_trace(inputs: MrInputs) -> tuple[tuple[str, str], ...]:
    """Which repository profile every agent of the workflow worked from (id @ commit)."""
    workflow = getattr(inputs.story, "workflow", None)
    profile_id = getattr(workflow, "repo_profile_id", None)
    if profile_id is None:
        return ()
    db = object_session(inputs.story)
    row = db.get(RepoProfile, profile_id) if db is not None else None
    value = f"{profile_id} @ {row.commit_sha[:12]}" if row is not None else str(profile_id)
    return (("Repository profile", value),)
