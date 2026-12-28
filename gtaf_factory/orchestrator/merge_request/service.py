"""Create the Draft merge request for a workflow that passed CI and review.

::

    REVIEW_PASSED -> gate -> target -> branch check -> (existing MR? adopt) / create Draft MR
                  -> MERGE_REQUEST artefact -> DRAFT_MR_CREATED -> AWAITING_HUMAN_REVIEW

A plain class with no LangGraph in it (``make_create_mr_node`` in ``gtaf_factory.orchestrator.graph.nodes`` is
the thin node around it), like ``CiStepService`` and ``ReviewStepService``. All GitLab access goes
through ``gtaf_factory.integrations.gitlab.GitLabService`` (handed in, so tests use a mock); this module holds
no credential and has no way to merge, approve or un-draft a merge request.

**The gate** (``gtaf_factory.orchestrator.merge_request.gate``; every condition must hold, each failure is a
``MergeRequestError`` with a category): the workflow is in ``REVIEW_PASSED``; the latest CI result
shows every required check passed (recomputed from the stored artefacts, so an AI review can
never stand in for a failed check); the latest review's decision is ``passed`` and is a review of
the current engineering run; the branch is ``ai-factory/<story-id>-<slug>``, exists on the remote,
still points at the reviewed commit and has at least one commit the target branch lacks.

**The target** is the per-repository config's ``base_branch``. It must be the branch the
Engineering Agent recorded branching from, and it must be on the policy's
``branches.allowed_mr_targets``. A missing config is an error: nothing defaults to main/master.

**Idempotent.** A workflow that already has a ``MERGE_REQUEST`` artefact gets that one back (and is
moved on if a crash left it short of ``AWAITING_HUMAN_REVIEW``); an open MR for the source branch
that GitLab already has (a crash between creating it and recording it, or someone else's) is
adopted, if it is a Draft to the right target, instead of creating a second.

**Failures keep the state.** Nothing moves the workflow unless the whole step succeeds; a failure
audits its category and leaves the workflow in ``REVIEW_PASSED`` (a technical failure also writes a
FAILED-status checkpoint; the VALID ones are untouched). Only transient GitLab categories are
``retryable``, and the GitLab client has already retried those under the retry policy; call the
step again to try once more. A gate failure is not retryable until the thing it names changes.

Audit events (all with ``event`` in the metadata): ``MR_CREATION`` ``mr_gate_passed`` /
``mr_gate_failed`` / ``mr_duplicate_prevented``, ``MR_CREATED`` ``draft_mr_created``, and
``FAILURE`` ``mr_creation_failed``. The state machine adds its own ``STATE_TRANSITIONED``.
"""

from __future__ import annotations

import enum
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, TypeVar

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.config import settings
from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.checkpoint import CheckpointStatus
from gtaf_factory.database.models.mr_sync import THREAD_ADDRESSED, THREAD_SEEN, MrFeedbackThread
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.factory_common.logging_setup import in_stage
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.integrations.gitlab import (
    BranchReadiness,
    GitLabIntegrationError,
    MergeRequestInfo,
)
from gtaf_factory.integrations.gitlab import PolicyViolationError as GitLabPolicyViolation
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.ci.gate_guard import evaluate_workflow_gate, gate_policy_from_engine
from gtaf_factory.orchestrator.default_policy import default_policy
from gtaf_factory.orchestrator.engineer.run_models import RepositoryConfig
from gtaf_factory.orchestrator.merge_request.description import (
    PipelineJobInfo,
    ProjectPipelineInfo,
    build_mr_description,
    build_mr_title,
    description_hash,
)
from gtaf_factory.orchestrator.merge_request.exceptions import (
    STAGE_CREATE,
    STAGE_GATE,
    STAGE_RECORD,
    STAGE_TARGET,
    MergeRequestError,
    MrFailureCategory,
)
from gtaf_factory.orchestrator.merge_request.gate import (
    BranchGateFacts,
    GateFailure,
    LocalGateFacts,
    branch_name_problem,
    evaluate_branch_gate,
    evaluate_local_gate,
    evaluate_target_alignment,
    raise_if_failed,
    state_failures,
)
from gtaf_factory.orchestrator.merge_request.inputs import MrInputs, description_data, load_inputs
from gtaf_factory.orchestrator.state_machine.audit import make_audit_listener
from gtaf_factory.orchestrator.state_machine.machine import WorkflowStateMachine
from gtaf_factory.orchestrator.traceability import (
    TraceabilityService,
    TraceReferences,
    trace_references,
)
from gtaf_factory.orchestrator.validation import ArtefactValidator, ValidationContext
from gtaf_factory.policy_engine import PolicyEngine, PolicyViolationError
from gtaf_factory.schemas.merge_request import MERGE_REQUEST_SCHEMA
from gtaf_factory.validation_engine.gate import GatePolicy

logger = get_logger(__name__)

ACTOR_ID = "merge_request_step"
PRODUCED_BY = "merge_request_step"

_SHA_RE = re.compile(r"^[0-9a-f]{40,64}$")
T = TypeVar("T")


class MergeRequestGitLab(Protocol):
    """What the step needs from ``GitLabService`` (tests hand in a mock of this)."""

    def compare_branch_to_target(
        self, workflow_id: str, source_branch: str, target_branch: str
    ) -> BranchReadiness: ...

    def get_remote_ref_sha(self, workflow_id: str, ref: str) -> str: ...

    def find_open_mrs_for_branch(
        self, workflow_id: str, source_branch: str
    ) -> list[MergeRequestInfo]: ...

    def create_draft_merge_request(
        self,
        workflow_id: str,
        source_branch: str,
        title: str,
        description: str,
        target_branch: str | None = None,
    ) -> MergeRequestInfo: ...


class MrOutcome(enum.StrEnum):
    CREATED = "created"  # a Draft MR was created now and recorded
    ADOPTED = "adopted"  # an open Draft MR for the branch already existed; recorded as it was
    ALREADY_RECORDED = "already_recorded"  # the workflow already had its MR artefact
    FAILED = "failed"  # only from ``run``: the failure, with its category (state preserved)


@dataclass(frozen=True, slots=True)
class MergeRequestResult:
    workflow_id: uuid.UUID
    outcome: MrOutcome
    from_state: WorkflowState
    to_state: WorkflowState
    artefact_id: str | None = None
    artefact_version: int | None = None
    iid: int | None = None
    url: str | None = None
    draft: bool | None = None
    error_category: str | None = None
    retryable: bool = False
    message: str | None = None


@dataclass(frozen=True, slots=True)
class TargetChoice:
    """Where the MR goes and why."""

    target: str
    base: str  # the branch the Engineering Agent branched from
    preferred: str | None  # the policy's preferred target, if any
    preferred_exists: bool | None  # None: not asked (no preference, or it is the base)
    fell_back: bool  # the preferred branch is not in the repository: the base is used

    @property
    def is_preferred(self) -> bool:
        return self.preferred is not None and self.target == self.preferred


class DraftMergeRequestService:
    def __init__(
        self,
        db: Session,
        gitlab: MergeRequestGitLab,
        *,
        repository: RepositoryConfig | None,
        policy: PolicyEngine | None = None,
        gate_policy: GatePolicy | None = None,
    ) -> None:
        self._db = db
        self._gitlab = gitlab
        self._repository = repository
        self._policy = policy or default_policy()
        self._gate_policy = gate_policy or gate_policy_from_engine(self._policy)
        self._artefacts = ArtefactService(db)
        self._audit = AuditService(db)
        self._validator = ArtefactValidator()

    # ----- entry points ---------------------------------------------------------------------

    @in_stage("merge_request")
    def run(self, workflow_id: uuid.UUID) -> MergeRequestResult:
        """``create``, but a failure comes back as an ``MrOutcome.FAILED`` result (what the graph
        node uses); the failure is already audited and the workflow's state preserved."""
        try:
            return self.create(workflow_id)
        except MergeRequestError as err:
            workflow = self._db.get(Workflow, workflow_id)
            state = workflow.current_state if workflow is not None else WorkflowState.NEW
            return MergeRequestResult(
                workflow_id=workflow_id,
                outcome=MrOutcome.FAILED,
                from_state=state,
                to_state=state,
                error_category=err.category.value,
                retryable=err.retryable,
                message=err.message,
            )

    @in_stage("merge_request")
    def create(self, workflow_id: uuid.UUID) -> MergeRequestResult:
        """Create (or find) the Draft MR and move the workflow to ``AWAITING_HUMAN_REVIEW``.

        Raises ``MergeRequestError`` (audited, state preserved) if it cannot.
        """
        workflow = self._db.get(Workflow, workflow_id)
        if workflow is None:
            raise MergeRequestError(
                MrFailureCategory.INVALID_WORKFLOW_STATE, f"workflow {workflow_id} not found"
            )
        from_state = workflow.current_state
        try:
            return self._create(workflow, from_state)
        except MergeRequestError as err:
            self._record_failure(workflow_id, from_state, err)
            raise

    # ----- the step -------------------------------------------------------------------------

    def _create(self, workflow: Workflow, from_state: WorkflowState) -> MergeRequestResult:
        workflow_id = workflow.workflow_id
        existing = self._existing_artefact(workflow_id)
        if existing is not None and not self._round_open(workflow_id, existing):
            return self._already_recorded(workflow, existing, from_state)

        raise_if_failed(state_failures(from_state), stage=STAGE_GATE)
        inputs = load_inputs(self._db, workflow_id)
        run = inputs.run.content
        story_id = str(inputs.story.content.get("story_id") or "")
        branch = str(run.get("branch") or "")
        commit_sha = str(run.get("commit_sha") or "")
        if not _SHA_RE.fullmatch(commit_sha):
            raise MergeRequestError(
                MrFailureCategory.INPUT_ARTEFACT_ERROR,
                "the engineering run recorded no pushed commit",
                stage=STAGE_GATE,
            )

        ci = evaluate_workflow_gate(self._db, workflow_id, policy=self._gate_policy)
        raise_if_failed(
            evaluate_local_gate(
                LocalGateFacts(
                    workflow_state=from_state,
                    ci_passed=ci.passed,
                    ci_reason=ci.reason,
                    review_decision=(
                        str(inputs.review.content.get("decision"))
                        if inputs.review is not None
                        else None
                    ),
                    review_covers_current_run=inputs.review_covers_run,
                    branch_name_problem=branch_name_problem(branch, story_id, self._policy),
                )
            ),
            stage=STAGE_GATE,
        )

        choice = self._choose_target(workflow_id, self._resolve_base(inputs))
        target = choice.target
        readiness = self._gitlab_call(
            lambda: self._gitlab.compare_branch_to_target(str(workflow_id), branch, target),
            stage=STAGE_GATE,
        )
        raise_if_failed(
            evaluate_branch_gate(
                BranchGateFacts(
                    source_exists=readiness.source_exists,
                    head_sha=readiness.head_sha,
                    expected_commit_sha=commit_sha,
                    commits_ahead=readiness.commits_ahead,
                )
            ),
            stage=STAGE_GATE,
        )
        if target != choice.base:
            # The MR goes somewhere other than the branch the work was reviewed against: make
            # sure it would show the same change (the target must contain the work's base).
            against_base = self._gitlab_call(
                lambda: self._gitlab.compare_branch_to_target(
                    str(workflow_id), branch, choice.base
                ),
                stage=STAGE_TARGET,
            )
            raise_if_failed(
                evaluate_target_alignment(
                    ahead_of_target=readiness.commits_ahead,
                    ahead_of_base=against_base.commits_ahead,
                ),
                stage=STAGE_TARGET,
            )
        self._audit_gate_passed(workflow_id, inputs, branch, choice, commit_sha)

        # The Traceability section reads its ids from the traceability service, the same source
        # as the trace API, so the two cannot disagree.
        references = trace_references(TraceabilityService(self._db).get_full_chain(workflow_id))
        data = description_data(inputs, references, self._project_pipeline(workflow_id, branch))
        data = _with_automatic_decisions(self._db, workflow_id, data)
        title = build_mr_title(data.story_id, data.story_title)
        description = build_mr_description(data)

        info, adopted = self._find_or_create(workflow_id, branch, target, title, description)
        return self._record(
            workflow,
            from_state,
            inputs,
            info,
            title=title,
            description=description,
            commit_sha=commit_sha,
            adopted=adopted,
            references=references,
            target_is_preferred=choice.is_preferred,
        )

    # ----- target ---------------------------------------------------------------------------

    def _resolve_base(self, inputs: MrInputs) -> str:
        """The branch the Engineering Agent branched from, checked against the repository config
        (a missing config is an error: nothing defaults to main or master)."""
        repo = self._repository
        if repo is None or not (repo.base_branch or "").strip():
            raise MergeRequestError(
                MrFailureCategory.TARGET_BRANCH_MISSING_CONFIG,
                "no target branch is configured for the repository (base_branch); the factory "
                "never defaults to main or master",
                stage=STAGE_TARGET,
            )
        configured = repo.base_branch.strip()
        recorded = inputs.run.content.get("repository") or {}
        if recorded.get("base_branch") != configured or (
            recorded.get("name") and recorded.get("name") != repo.name
        ):
            raise MergeRequestError(
                MrFailureCategory.TARGET_BRANCH_MISMATCH,
                "the configured target is not the repository and branch the Engineering Agent "
                "branched from",
                stage=STAGE_TARGET,
                details={
                    "configured_base_branch": configured,
                    "recorded_base_branch": recorded.get("base_branch"),
                },
            )
        return configured

    def _choose_target(self, workflow_id: uuid.UUID, base: str) -> TargetChoice:
        """The policy's preferred branch (``dev``) if the repository has it, else ``base``.

        The factory never creates the preferred branch: it may only create ``ai-factory/``
        branches, and a branch it made would not be protected, which the repository check requires
        of any base. Whichever branch is chosen must be on the policy allowlist.
        """
        preferred = self._policy.preferred_mr_target
        if preferred is None or preferred == base:
            return TargetChoice(
                self._allowed(base, workflow_id, is_base=True),
                base,
                preferred,
                None,
                fell_back=False,
            )
        if self._branch_exists(workflow_id, preferred):
            return TargetChoice(
                self._allowed(preferred, workflow_id), base, preferred, True, fell_back=False
            )
        return TargetChoice(
            self._allowed(base, workflow_id, is_base=True), base, preferred, False, fell_back=True
        )

    def _branch_exists(self, workflow_id: uuid.UUID, branch: str) -> bool:
        try:
            self._gitlab_call(
                lambda: self._gitlab.get_remote_ref_sha(str(workflow_id), branch),
                stage=STAGE_TARGET,
            )
        except MergeRequestError as err:
            if err.category is MrFailureCategory.REPOSITORY_NOT_FOUND:
                return False  # GitLab: no such branch
            raise
        return True

    def _allowed(self, target: str, workflow_id: uuid.UUID, *, is_base: bool = False) -> str:
        """The policy's verdict on ``target``. ``is_base``: it is the repository's own configured
        base branch (already checked to be the branch the work was branched from), which the
        policy may allow without listing it."""
        try:
            return self._policy.check_mr_target(
                target, workflow_id=str(workflow_id), repository_base=target if is_base else None
            )
        except PolicyViolationError as exc:
            raise MergeRequestError(
                MrFailureCategory.TARGET_BRANCH_NOT_ALLOWED,
                f"the target branch is refused by the policy: {exc.message}",
                stage=STAGE_TARGET,
                details={"rule_id": exc.rule_id, "target_branch": target[:200]},
            ) from None

    # ----- GitLab ---------------------------------------------------------------------------

    def _project_pipeline(self, workflow_id: uuid.UUID, branch: str) -> ProjectPipelineInfo:
        """The project's own GitLab pipeline for the branch, best effort.

        It is shown next to the factory's sandbox checks so a reader can tell them apart: a
        description that only said "CI passed" hid failed project pipelines (audit of
        six Flutter merge requests). Reading it never blocks the MR: a failure is reported as
        "not read" with its reason.
        """
        if not settings.project_pipeline_enabled:
            return ProjectPipelineInfo(status="not_read", note="reading the pipeline is turned off")
        reader = getattr(self._gitlab, "latest_pipeline_for_branch", None)
        if reader is None:
            return ProjectPipelineInfo(status="not_read", note="this GitLab client cannot read it")
        try:
            found = reader(str(workflow_id), branch)
        except GitLabIntegrationError as exc:
            return ProjectPipelineInfo(status="not_read", note=f"GitLab said: {exc.message}"[:200])
        if found is None:
            return ProjectPipelineInfo(status="not_found")
        return ProjectPipelineInfo(
            status=str(found.status or "unknown"),
            pipeline_id=found.pipeline_id,
            jobs=tuple(PipelineJobInfo(j.name, j.status) for j in found.jobs),
        )

    def _gitlab_call(self, call: Callable[[], T], *, stage: str) -> T:
        try:
            return call()
        except GitLabIntegrationError as exc:
            raise self._from_gitlab(exc, stage) from None

    @staticmethod
    def _from_gitlab(exc: GitLabIntegrationError, stage: str) -> MergeRequestError:
        details: dict[str, Any] = {"gitlab_category": exc.category.value, **exc.details}
        if isinstance(exc, GitLabPolicyViolation) and "iid" in exc.details:
            category = MrFailureCategory.MR_NOT_DRAFT  # created, but GitLab does not call it Draft
        elif exc.category.value in MrFailureCategory.__members__:
            category = MrFailureCategory(exc.category.value)  # same name on both sides
        else:  # GIT_COMMAND_FAILED, NO_CHANGES, BRANCH_ALREADY_EXISTS: GitLab said no
            category = MrFailureCategory.GITLAB_ERROR
        return MergeRequestError(category, exc.message, stage=stage, details=details)

    def _find_or_create(
        self, workflow_id: uuid.UUID, branch: str, target: str, title: str, description: str
    ) -> tuple[MergeRequestInfo, bool]:
        found = self._gitlab_call(
            lambda: self._gitlab.find_open_mrs_for_branch(str(workflow_id), branch),
            stage=STAGE_CREATE,
        )
        if found:
            info = self._adoptable(found, target)
            self._audit_duplicate(workflow_id, "gitlab", info.iid, info.url)
            return info, True
        info = self._gitlab_call(
            lambda: self._gitlab.create_draft_merge_request(
                str(workflow_id), branch, title, description, target
            ),
            stage=STAGE_CREATE,
        )
        self._verify(info, branch, target)
        return info, info.reused

    @staticmethod
    def _adoptable(found: list[MergeRequestInfo], target: str) -> MergeRequestInfo:
        """The existing open MR to adopt: a Draft from the branch to ``target``."""
        right_target = [m for m in found if m.target_branch == target]
        if not right_target:
            raise MergeRequestError(
                MrFailureCategory.DUPLICATE_MR_CONFLICT,
                "an open merge request for this branch already exists with a different target",
                stage=STAGE_CREATE,
                details={"iid": found[0].iid, "its_target": found[0].target_branch},
            )
        drafts = [m for m in right_target if m.draft]
        if not drafts:
            raise MergeRequestError(
                MrFailureCategory.MR_NOT_DRAFT,
                "an open merge request for this branch exists but is not a Draft; "
                "the factory does not touch it",
                stage=STAGE_CREATE,
                details={"iid": right_target[0].iid},
            )
        return drafts[0]

    @staticmethod
    def _verify(info: MergeRequestInfo, branch: str, target: str) -> None:
        if not info.draft:
            raise MergeRequestError(
                MrFailureCategory.MR_NOT_DRAFT,
                "the merge request was created but GitLab does not report it as a Draft",
                stage=STAGE_CREATE,
                details={"iid": info.iid},
            )
        if info.source_branch != branch or info.target_branch != target:
            raise MergeRequestError(
                MrFailureCategory.POLICY_VIOLATION,
                "the merge request GitLab reports does not have the requested branches",
                stage=STAGE_CREATE,
                details={"iid": info.iid},
            )

    # ----- recording ------------------------------------------------------------------------

    def _record(
        self,
        workflow: Workflow,
        from_state: WorkflowState,
        inputs: MrInputs,
        info: MergeRequestInfo,
        *,
        title: str,
        description: str,
        commit_sha: str,
        adopted: bool,
        references: TraceReferences,
        target_is_preferred: bool,
    ) -> MergeRequestResult:
        assert inputs.review is not None  # the gate needs a passing review
        workflow_id = workflow.workflow_id
        content: dict[str, Any] = {
            "schema_version": MERGE_REQUEST_SCHEMA,
            "workflow_id": str(workflow_id),
            "repository": self._repository.name if self._repository else "",
            "mr_iid": info.iid,
            "mr_url": info.url,
            "title": info.title or title,
            "source_branch": info.source_branch,
            "target_branch": info.target_branch,
            "draft": info.draft,
            "commit_sha": commit_sha,
            "description_hash": description_hash(description),
            "adopted_existing": adopted,
            "target_is_preferred": target_is_preferred,
            "source_story_id": str(inputs.story.artefact_id),
            "source_story_version": inputs.story.version,
            "source_design_id": str(inputs.design.artefact_id),
            "source_design_version": inputs.design.version,
            "source_engineering_run_id": str(inputs.run.artefact_id),
            "source_engineering_run_version": inputs.run.version,
            "source_ci_result_id": str(inputs.ci.artefact_id),
            "source_ci_result_version": inputs.ci.version,
            "source_review_id": str(inputs.review.artefact_id),
            "source_review_version": inputs.review.version,
            "iteration": inputs.run.content.get("iteration"),
            "revision_round": self._open_round(workflow_id),
        }
        result = self._validator.validate(
            ArtefactType.MERGE_REQUEST,
            content,
            ValidationContext(artefact_repository=self._artefacts),
        )
        if not result.valid:
            raise MergeRequestError(
                MrFailureCategory.INPUT_ARTEFACT_ERROR,
                "the merge request record is invalid: "
                + "; ".join(f"{e.path}: {e.message}" for e in result.errors[:5]),
                stage=STAGE_RECORD,
            )
        parents = [inputs.review.artefact_id, inputs.run.artefact_id]
        existing = self._existing_artefact(workflow_id)
        if existing is None:
            artefact = self._artefacts.create(
                workflow_id=workflow_id,
                type=ArtefactType.MERGE_REQUEST,
                content=content,
                produced_by=PRODUCED_BY,
                status=ArtefactStatus.DRAFT,
                parent_ids=parents,
                actor_type=AuditActorType.SYSTEM,
            )
        else:  # an earlier record exists (not reachable from ``_create``): version it
            artefact = self._artefacts.create_version(
                existing.artefact_id,
                content,
                produced_by=PRODUCED_BY,
                status=ArtefactStatus.DRAFT,
                parent_ids=parents,
                actor_type=AuditActorType.SYSTEM,
            )

        self._advance(workflow, artefact)
        self._audit.record(
            workflow_id=workflow_id,
            event_type=AuditEventType.MR_CREATED,
            actor_type=AuditActorType.SYSTEM,
            actor_id=ACTOR_ID,
            metadata={
                "event": "draft_mr_created",
                "workflow_id": str(workflow_id),
                "mr_iid": info.iid,
                "mr_url": info.url,
                "source_branch": info.source_branch,
                "target_branch": info.target_branch,
                "draft": info.draft,
                "commit_sha": commit_sha,
                "description_hash": content["description_hash"],
                "adopted_existing": adopted,
                "artefact_id": str(artefact.artefact_id),
                "artefact_version": artefact.version,
            },
        )
        self._audit_traceability(workflow_id, artefact, info, references)
        self._checkpoint(workflow, artefact)
        self._db.commit()
        self._answer_threads(workflow_id, info.iid, commit_sha, content["revision_round"])
        logger.info(
            "workflow %s: Draft MR !%s %s (%s)",
            workflow_id,
            info.iid,
            "adopted" if adopted else "created",
            workflow.current_state,
        )
        return MergeRequestResult(
            workflow_id=workflow_id,
            outcome=MrOutcome.ADOPTED if adopted else MrOutcome.CREATED,
            from_state=from_state,
            to_state=workflow.current_state,
            artefact_id=str(artefact.artefact_id),
            artefact_version=artefact.version,
            iid=info.iid,
            url=info.url,
            draft=info.draft,
        )

    def _advance(self, workflow: Workflow, artefact: Artefact) -> None:
        """``REVIEW_PASSED -> DRAFT_MR_CREATED -> AWAITING_HUMAN_REVIEW`` (or the rest of it)."""
        machine = WorkflowStateMachine(
            [
                make_audit_listener(
                    self._db,
                    actor_id=ACTOR_ID,
                    extra_metadata={
                        "merge_request_artefact_id": str(artefact.artefact_id),
                        "merge_request_version": artefact.version,
                    },
                )
            ]
        )
        if workflow.current_state is WorkflowState.REVIEW_PASSED:
            machine.transition(self._db, workflow, WorkflowState.DRAFT_MR_CREATED)
        if workflow.current_state is WorkflowState.DRAFT_MR_CREATED:
            machine.transition(self._db, workflow, WorkflowState.AWAITING_HUMAN_REVIEW)

    def _checkpoint(self, workflow: Workflow, artefact: Artefact) -> None:
        CheckpointService(self._db).create(
            workflow.workflow_id,
            workflow.current_state,
            iteration_count=workflow.iteration_count,
            artefact_refs=[artefact.id],
            orchestrator_context={
                "step": "merge_request",
                "merge_request_artefact_id": str(artefact.artefact_id),
                "mr_iid": artefact.content.get("mr_iid"),
            },
        )

    def _open_round(self, workflow_id: uuid.UUID) -> int:
        """The newest revision round a person asked for (0: none)."""
        rounds = [
            int(a.content.get("revision_round") or 0)
            for a in self._artefacts.get_for_workflow(workflow_id)
            if a.type is ArtefactType.MR_REVIEW_FEEDBACK
        ]
        return max(rounds, default=0)

    def _round_open(self, workflow_id: uuid.UUID, recorded: Artefact) -> bool:
        """True when a revision round started after ``recorded`` was written: the MR needs a
        new record (and the threads an answer) instead of the old one being returned."""
        return self._open_round(workflow_id) > int(recorded.content.get("revision_round") or 0)

    def _answer_threads(
        self, workflow_id: uuid.UUID, mr_iid: int, commit_sha: str, revision_round: int
    ) -> None:
        """Reply to each review thread of the round with the commit that came out of it.

        Never resolves a thread (the reviewer does) and never fails the step: a reply GitLab
        refuses is stored on the thread's row. A client without replies (a test mock) is skipped.
        """
        if revision_round < 1:
            return
        reply = getattr(self._gitlab, "reply_to_mr_discussion", None)
        rows = list(
            self._db.scalars(
                select(MrFeedbackThread).where(
                    MrFeedbackThread.workflow_id == workflow_id,
                    MrFeedbackThread.round == revision_round,
                    MrFeedbackThread.status == THREAD_SEEN,
                )
            )
        )
        for row in rows:
            row.status = THREAD_ADDRESSED
            row.addressed_sha = commit_sha
            if reply is None:
                continue
            try:
                reply(
                    str(workflow_id),
                    mr_iid,
                    row.discussion_id,
                    f"Revision round {revision_round} pushed {commit_sha[:12]} in response to "
                    "this review. Please check it and resolve this thread if it is right.",
                )
            except GitLabIntegrationError as exc:
                row.reason = f"reply not posted: {exc.message}"[:300]
        self._db.commit()

    def _existing_artefact(self, workflow_id: uuid.UUID) -> Artefact | None:
        rows = [
            a
            for a in self._artefacts.get_for_workflow(workflow_id)
            if a.type is ArtefactType.MERGE_REQUEST
        ]
        if not rows:
            return None
        return self._artefacts.get_latest_version(rows[0].artefact_id)

    def _already_recorded(
        self, workflow: Workflow, artefact: Artefact, from_state: WorkflowState
    ) -> MergeRequestResult:
        """The workflow already has its MR: return it, and finish a move a crash left short."""
        content = artefact.content
        self._audit_duplicate(
            workflow.workflow_id, "artefact", content.get("mr_iid"), content.get("mr_url")
        )
        if from_state in (WorkflowState.REVIEW_PASSED, WorkflowState.DRAFT_MR_CREATED):
            self._advance(workflow, artefact)
            self._checkpoint(workflow, artefact)
        self._db.commit()
        return MergeRequestResult(
            workflow_id=workflow.workflow_id,
            outcome=MrOutcome.ALREADY_RECORDED,
            from_state=from_state,
            to_state=workflow.current_state,
            artefact_id=str(artefact.artefact_id),
            artefact_version=artefact.version,
            iid=content.get("mr_iid"),
            url=content.get("mr_url"),
            draft=content.get("draft"),
        )

    # ----- audit ----------------------------------------------------------------------------

    def _audit_gate_passed(
        self,
        workflow_id: uuid.UUID,
        inputs: MrInputs,
        branch: str,
        choice: TargetChoice,
        commit_sha: str,
    ) -> None:
        assert inputs.review is not None
        self._audit.record(
            workflow_id=workflow_id,
            event_type=AuditEventType.MR_CREATION,
            actor_type=AuditActorType.SYSTEM,
            actor_id=ACTOR_ID,
            metadata={
                "event": "mr_gate_passed",
                "workflow_id": str(workflow_id),
                "source_branch": branch,
                "target_branch": choice.target,
                "engineering_base_branch": choice.base,
                "preferred_target": choice.preferred,
                "preferred_target_exists": choice.preferred_exists,
                "fell_back_to_base": choice.fell_back,
                "commit_sha": commit_sha,
                "ci_result_id": str(inputs.ci.artefact_id),
                "ci_result_version": inputs.ci.version,
                "review_id": str(inputs.review.artefact_id),
                "review_version": inputs.review.version,
            },
        )
        self._db.commit()  # a later failure must not erase that the gate was passed

    def _audit_traceability(
        self,
        workflow_id: uuid.UUID,
        artefact: Artefact,
        info: MergeRequestInfo,
        used: TraceReferences,
    ) -> None:
        """The description was written before the MR existed, so it cannot name the MR's IID.
        Record the final IID against the chain, and whether the ids the description used are
        still exactly the ones the traceability service returns now that the MR is recorded."""
        chain = TraceabilityService(self._db).get_full_chain(workflow_id)
        now = trace_references(chain)
        consistent = (
            now.research == used.research
            and now.opportunity == used.opportunity
            and now.story == used.story
            and now.design == used.design
            and now.iterations == used.iterations
        )
        self._audit.record(
            workflow_id=workflow_id,
            event_type=AuditEventType.MR_CREATION,
            actor_type=AuditActorType.SYSTEM,
            actor_id=ACTOR_ID,
            metadata={
                "event": "mr_traceability_finalised",
                "workflow_id": str(workflow_id),
                "mr_iid": info.iid,
                "mr_url": info.url,
                "mr_ref": now.merge_request,
                "mr_artefact_id": str(artefact.artefact_id),
                "iterations": len(now.iterations),
                "description_ids_match_trace": consistent,
            },
        )

    def _audit_duplicate(
        self, workflow_id: uuid.UUID, source: str, iid: object, url: object
    ) -> None:
        self._audit.record(
            workflow_id=workflow_id,
            event_type=AuditEventType.MR_CREATION,
            actor_type=AuditActorType.SYSTEM,
            actor_id=ACTOR_ID,
            metadata={
                "event": "mr_duplicate_prevented",
                "workflow_id": str(workflow_id),
                "found_in": source,  # "artefact" (we recorded it) or "gitlab" (the branch has one)
                "mr_iid": iid,
                "mr_url": url,
            },
        )

    def _record_failure(
        self, workflow_id: uuid.UUID, from_state: WorkflowState, err: MergeRequestError
    ) -> None:
        """Audit a failure and keep the workflow where it was (nothing of the step survives)."""
        self._db.rollback()
        common: dict[str, Any] = {
            "workflow_id": str(workflow_id),
            "category": err.category.value,
            "retryable": err.retryable,
            "stage": err.stage,
            "from_state": str(from_state),
            "message": err.message,
        }
        if err.stage in (STAGE_GATE, STAGE_TARGET):
            self._audit.record(
                workflow_id=workflow_id,
                event_type=AuditEventType.MR_CREATION,
                actor_type=AuditActorType.SYSTEM,
                actor_id=ACTOR_ID,
                metadata={
                    "event": "mr_gate_failed",
                    **common,
                    "reasons": err.details.get("reasons", []),
                },
            )
        else:
            self._audit.record(
                workflow_id=workflow_id,
                event_type=AuditEventType.FAILURE,
                actor_type=AuditActorType.SYSTEM,
                actor_id=ACTOR_ID,
                metadata={"event": "mr_creation_failed", **common, "details": err.details},
            )
            workflow = self._db.get(Workflow, workflow_id)
            CheckpointService(self._db).create(
                workflow_id,
                from_state,
                status=CheckpointStatus.FAILED,
                iteration_count=workflow.iteration_count if workflow is not None else 0,
                error_message=f"Draft MR creation failed: {err.category.value}",
                orchestrator_context={
                    "step": "merge_request",
                    "failure_category": err.category.value,
                    "retryable": err.retryable,
                    "last_valid_state": str(from_state),
                },
            )
        self._db.commit()
        logger.warning(
            "workflow %s: Draft MR not created (%s, retryable=%s)",
            workflow_id,
            err.category.value,
            err.retryable,
        )


__all__ = [
    "DraftMergeRequestService",
    "GateFailure",
    "MergeRequestGitLab",
    "MergeRequestResult",
    "MrOutcome",
]


def _with_automatic_decisions(db: Session, workflow_id: uuid.UUID, data: Any) -> Any:
    """``data`` with full automation's decisions for the workflow (unchanged when there are none).
    Read from the audit trail (``AUTOMATIC_DECISION``), oldest first."""
    from dataclasses import replace as _replace

    from gtaf_factory.database.models.audit_event import AuditEvent, AuditEventType

    events = (
        db.query(AuditEvent)
        .filter(
            AuditEvent.workflow_id == workflow_id,
            AuditEvent.event_type == AuditEventType.AUTOMATIC_DECISION,
        )
        .order_by(AuditEvent.sequence)
        .all()
    )
    if not events:
        return data
    lines = []
    who = ""
    for event in events:
        meta = event.event_metadata or {}
        who = who or str(meta.get("on_behalf_of") or "")
        lines.append(
            f"{meta.get('gate', '?')}: {meta.get('decision', '?')}, {meta.get('summary', '')}"
        )
    return _replace(data, automation_on_behalf_of=who, automatic_decisions=lines)
