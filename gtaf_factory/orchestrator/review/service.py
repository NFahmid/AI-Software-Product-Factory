"""The Reviewer Agent's orchestration: refuse unless CI passed, review, guard, persist, audit.

::

    run_review(workflow, iteration)
      -> workflow in REVIEW_RUNNING?                    no  -> refuse (audit)
      -> CI gate passed for this iteration?             no  -> refuse (audit), fail closed
      -> assemble the context (story, design, diff, CI summary) -> manifest
      -> REVIEW_STARTED, AgentExecution started
      -> ReviewerAgent -> parse -> schema validation (existing layer) -> guardrails
           invalid / inconsistent -> bounded retry with the errors as correction feedback
           still invalid at the limit -> categorised ReviewGenerationFailedError
      -> REVIEW_REPORT artefact (new version of the workflow's review lineage),
         AgentExecution completed (tokens, cost), REVIEW_COMPLETED

What this does *not* do: it performs no workflow state transition. A refused or failed review
leaves the workflow exactly in the state it found, and its last valid checkpoint untouched;
what a failed review means for the loop (``CHANGES_REQUIRED``, ``FAILED``, the iteration cap) is
decided by the review graph node. ``run_review`` is the one callable that node needs.

The model never decides identity or authority. ``review_id`` and ``source_engineering_run_id``
are set here, whatever the model wrote; ``passed`` is never accepted against a blocking issue or
a CI result that did not pass; the CI gate is evaluated from the stored artefacts, not from
anything the model or the caller says.

Commits: ``run`` commits at the end of a successful review, and also after recording a refusal
or a failure, because the caller is about to see an exception and an unrelated rollback must not
erase the audit trail (same reasoning as ``gtaf_factory.orchestrator.ci.gate_guard.record_gate_rejection``).
Nothing but audit and execution rows is written before a review passes validation.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, NoReturn

from sqlalchemy.orm import Session

from gtaf_factory.agents.reviewer import (
    AGENT_TYPE,
    ReviewContext,
    ReviewerAgent,
    ReviewerAgentOutput,
    ReviewOutputParseError,
    check_artefact_citations,
    check_review_consistency,
    check_review_guardrails,
    parse_review_output,
    render_review_input,
    repair_references,
)
from gtaf_factory.database.config import Settings
from gtaf_factory.database.config import settings as default_settings
from gtaf_factory.database.models.agent_execution import AgentExecution
from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.factory_common.progress import ProgressSink, reported_step, short_reason
from gtaf_factory.factory_common.redaction import default_redactor, get_logger, scrub
from gtaf_factory.factory_common.story_kinds import is_access_story
from gtaf_factory.integrations.llm.exceptions import (
    LLMProviderError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from gtaf_factory.integrations.llm.factory import build_reviewer_llm_provider
from gtaf_factory.integrations.llm.provider import LLMProvider
from gtaf_factory.integrations.llm.types import LLMResponse
from gtaf_factory.orchestrator.agent_executions.llm_retry import is_transient
from gtaf_factory.orchestrator.agent_executions.service import AgentExecutionService
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.ci.gate_guard import current_engineering_run, evaluate_workflow_gate
from gtaf_factory.orchestrator.default_policy import default_policy
from gtaf_factory.orchestrator.review.assembler import AssembledReview, ReviewContextAssembler
from gtaf_factory.orchestrator.review.diff import DiffSource
from gtaf_factory.orchestrator.review.exceptions import (
    ReviewError,
    ReviewFailureCategory,
    ReviewGenerationFailedError,
    ReviewInputError,
    ReviewNotAllowedError,
)
from gtaf_factory.orchestrator.review.independence import (
    IndependenceAssessment,
    ModelIdentity,
    assess_independence,
    engineering_identity,
)
from gtaf_factory.orchestrator.validation import ArtefactValidator, ValidationContext
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.schemas.review import (
    CURRENT_REVIEW_SCHEMA,
    PROVENANCE_FIELDS,
    ReviewArtefact,
    describe_blocking,
)
from gtaf_factory.validation_engine.gate import GatePolicy

logger = get_logger(__name__)

#: The only state a review runs in. Entering it already requires a passed CI gate (the state
#: machine guards it); the gate is evaluated again here, from the stored artefacts.
REVIEW_STATE = WorkflowState.REVIEW_RUNNING
PRECONDITION_ACTOR_ID = "review_precondition"


def _provider_category(exc: LLMProviderError) -> ReviewFailureCategory:
    """The failure category of a provider error, named as in the retry policy."""
    if isinstance(exc, LLMRateLimitError):
        return ReviewFailureCategory.RATE_LIMITED
    if isinstance(exc, LLMTimeoutError):
        return ReviewFailureCategory.TIMEOUT
    return ReviewFailureCategory.LLM_API_ERROR


@dataclass(frozen=True, slots=True)
class ReviewRunResult:
    """What a successful review leaves behind (and what the review graph node routes on)."""

    review_artefact: Artefact
    content: dict[str, Any]
    iteration: int
    attempts: int
    execution_id: uuid.UUID | None
    manifest: dict[str, Any]
    input_tokens: int | None
    output_tokens: int | None
    estimated_cost: Decimal | None
    #: True when a review of this very engineering run already existed and was returned as it
    #: is: no model was called and nothing was stored (see ``ReviewService.run``).
    reused: bool = False

    @property
    def decision(self) -> str:
        return str(self.content["decision"])


@dataclass(slots=True)
class _Usage:
    """Tokens and cost of every attempt, failed ones included (FR-17). None until reported."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    cost: Decimal | None = None

    def add(self, response: LLMResponse) -> None:
        if response.usage.input_tokens is not None:
            self.input_tokens = (self.input_tokens or 0) + response.usage.input_tokens
        if response.usage.output_tokens is not None:
            self.output_tokens = (self.output_tokens or 0) + response.usage.output_tokens
        if response.estimated_cost_usd is not None:
            self.cost = (self.cost or Decimal(0)) + Decimal(str(response.estimated_cost_usd))


@dataclass(frozen=True, slots=True)
class _Rejection:
    category: ReviewFailureCategory
    errors: list[dict[str, str]]

    @property
    def feedback(self) -> str:
        return "\n".join(f"{e['path']} [{e['code']}] {e['message']}" for e in self.errors)


def _assembled_summary(assembled: AssembledReview) -> str:
    """What the Reviewer was given, in one line (counts only)."""
    context = assembled.context
    diff = context.diff
    parts = [f"{len(diff.changed_files)} changed file(s), +{diff.additions} -{diff.deletions}"]
    if context.full_files:
        parts.append(f"{len(context.full_files)} read in full")
    if context.previous_issues:
        parts.append(f"{len(context.previous_issues)} earlier issue(s) to re-check")
    if context.manifest.attachments:
        parts.append(f"{len(context.manifest.attachments)} attached file(s)")
    if diff.truncated:
        parts.append("diff cut to fit")
    return ", ".join(parts)


def _verdict_summary(content: dict[str, Any]) -> str:
    """The verdict of an accepted review in one line."""
    other = len(content.get("non_blocking_issues") or [])
    return (
        f"{content.get('decision')}: {describe_blocking(content)} blocking, "
        f"{other} non-blocking issue(s)"
    )


class ReviewService:
    def __init__(
        self,
        db: Session,
        agent: ReviewerAgent,
        diff_source: DiffSource,
        config: Settings = default_settings,
        gate_policy: GatePolicy = GatePolicy(),  # noqa: B008 - frozen, immutable default
        policy: PolicyEngine | None = None,
        progress: ProgressSink | None = None,
    ) -> None:
        self._db = db
        self._agent = agent
        # Optional observer (a front-end): with one, the answer is streamed and reported to it;
        # without, the review is exactly what it always was.
        self._progress = progress
        self._policy = policy
        self._config = config
        self._gate_policy = gate_policy
        self._artefacts = ArtefactService(db)
        self._executions = AgentExecutionService(db)
        self._audit = AuditService(db)
        self._validator = ArtefactValidator()
        self._assembler = ReviewContextAssembler(
            db, diff_source, diff_budget_bytes=config.review_max_diff_bytes
        )

    def run(self, workflow_id: uuid.UUID, iteration: int | None = None) -> ReviewRunResult:
        """Review the engineering change of ``iteration`` (default: the current one)."""
        workflow = self._db.get(Workflow, workflow_id)
        if workflow is None:
            raise ReviewInputError(
                "Workflow was not found.",
                ReviewFailureCategory.INPUT_ARTEFACT_ERROR,
                workflow_id,
                iteration,
            )
        if workflow.current_state is not REVIEW_STATE:
            self._refuse(
                ReviewNotAllowedError(
                    f"A review requires the workflow in {REVIEW_STATE}, not "
                    f"{workflow.current_state}.",
                    ReviewFailureCategory.INVALID_WORKFLOW_STATE,
                    workflow_id,
                    iteration,
                )
            )

        # One review per engineering run: a repeated call (a resumed workflow, a retried node)
        # returns the stored review. Nothing is regenerated and the model is not called.
        existing = self._existing_review(workflow_id, iteration)
        if existing is not None:
            return self._reuse(existing, iteration)

        decision = evaluate_workflow_gate(self._db, workflow_id, iteration, self._gate_policy)
        if not decision.passed:
            self._refuse(
                ReviewNotAllowedError(
                    "The CI gate did not pass, so the change is not reviewed "
                    f"({decision.outcome.value}): {decision.reason}",
                    ReviewFailureCategory.CI_GATE_NOT_PASSED,
                    workflow_id,
                    decision.iteration,
                    decision,
                ),
                gate=decision.to_dict(),
            )
        assert decision.iteration is not None  # a passed gate always names its iteration

        # Independence is checked before anything is fetched or paid for. The Engineering side
        # is what its own execution recorded, not what the configuration says today.
        run = current_engineering_run(self._artefacts, workflow_id, decision.iteration)
        engineering = (
            engineering_identity(self._db, run) if run is not None else ModelIdentity(None, None)
        )
        assessment = assess_independence(
            self._config.reviewer_independence_policy, self._configured_reviewer(), engineering
        )
        if assessment.violation:
            self._refuse(
                ReviewNotAllowedError(
                    f"The independence policy '{assessment.policy.value}' refuses this review: "
                    f"{assessment.reason}.",
                    ReviewFailureCategory.INDEPENDENCE_POLICY_VIOLATION,
                    workflow_id,
                    decision.iteration,
                ),
                event_type=AuditEventType.REVIEW_INDEPENDENCE_VIOLATION,
                independence=assessment.to_record(),
            )

        try:
            with reported_step(
                self._progress,
                "review",
                "Fetching the change from GitLab and assembling what the Reviewer reads: "
                "story, design, diff, CI result",
            ) as step:
                assembled = self._assembler.assemble(workflow_id, decision.iteration)
                step.result = _assembled_summary(assembled)
        except ReviewInputError as exc:
            self._refuse(exc)
        self._require_same_ci(assembled, decision.ci_result_artefact_id, decision.ci_result_version)

        return self._review(workflow, assembled, engineering, assessment)

    def _existing_review(self, workflow_id: uuid.UUID, iteration: int | None) -> Artefact | None:
        """The stored review of the current engineering run (same lineage and version), if any.

        Only ``review/2`` content names the run version it judged, so only those match: an older
        ``review/1`` artefact is never taken for the review of a run.
        """
        run = current_engineering_run(self._artefacts, workflow_id, iteration)
        if run is None:
            return None
        matches = [
            a
            for a in self._artefacts.get_for_workflow(workflow_id)
            if a.type is ArtefactType.REVIEW_REPORT
            and a.content.get("source_engineering_run_id") == str(run.artefact_id)
            and a.content.get("source_engineering_run_version") == run.version
        ]
        return max(matches, key=lambda a: (a.created_at, a.version)) if matches else None

    def _reuse(self, review: Artefact, iteration: int | None) -> ReviewRunResult:
        content = dict(review.content)
        reviewed = content.get("iteration")
        self._event(
            review.workflow_id,
            AuditEventType.REVIEW_COMPLETED,
            "review_reused",
            reviewed if isinstance(reviewed, int) else iteration,
            artefact_id=str(review.artefact_id),
            artefact_version=review.version,
            review_id=content.get("review_id"),
            decision=content.get("decision"),
            reused=True,
            reason="a review of this engineering run already exists; the model was not called",
        )
        self._db.commit()
        logger.info(
            "review reused workflow_id=%s review=%s v%d",
            review.workflow_id,
            content.get("review_id"),
            review.version,
        )
        return ReviewRunResult(
            review_artefact=review,
            content=content,
            iteration=reviewed if isinstance(reviewed, int) else (iteration or 0),
            attempts=0,
            execution_id=review.execution_id,
            manifest={},
            input_tokens=None,
            output_tokens=None,
            estimated_cost=None,
            reused=True,
        )

    def _model_for(self, context: ReviewContext) -> str:
        """The model that reviews this change: the stronger one configured for access stories (who
        may see or change something), else the Reviewer's usual model."""
        access = (self._config.reviewer_llm_model_access or "").strip()
        if access and is_access_story(context.story):
            return access
        return self._config.reviewer_llm_model

    def _configured_reviewer(self) -> ModelIdentity:
        return ModelIdentity(self._config.reviewer_llm_provider, self._config.reviewer_llm_model)

    def _correction_retries(self) -> int:
        """Schema-correction retries: the setting if given, else the existing retry policy."""
        configured = self._config.review_max_validation_retries
        if configured is not None:
            return configured
        return (self._policy or default_policy()).schema_correction_attempts()

    # -- the review ------------------------------------------------------------------------

    def _review(
        self,
        workflow: Workflow,
        assembled: AssembledReview,
        engineering: ModelIdentity,
        assessment: IndependenceAssessment,
    ) -> ReviewRunResult:
        context = assembled.context
        workflow_id = workflow.workflow_id
        iteration = context.iteration
        manifest = context.manifest.to_dict()
        input_ids = assembled.parent_ids

        chosen_model = self._model_for(context)
        execution = self._executions.start(
            workflow_id=workflow_id,
            agent_type=AGENT_TYPE,
            model=chosen_model,
            provider=self._config.reviewer_llm_provider,
            input_artefact_ids=input_ids,
            run_metadata={
                "iteration": iteration,
                **(
                    {"repo_profile": context.project_context.reference()}
                    if context.project_context is not None
                    else {}
                ),
            },
        )
        execution.run_metadata = {
            **(execution.run_metadata or {}),
            "independence": assessment.to_record(),
        }
        if assessment.warning:
            logger.warning(
                "reviewer independence not shown workflow_id=%s iteration=%d policy=%s: %s",
                workflow_id,
                iteration,
                assessment.policy.value,
                assessment.reason,
            )
        self._event(
            workflow_id,
            AuditEventType.REVIEW_STARTED,
            "review_started",
            iteration,
            execution_id=str(execution.execution_id),
            review_id=context.review_id,
            prompt_version=self._agent.prompt_version_for(context),
            context_sha256=render_review_input(context).sha256,
            independence=assessment.to_record(),
            independence_warning=assessment.reason if assessment.warning else None,
            manifest=manifest,
        )
        self._db.commit()

        max_attempts = self._correction_retries() + 1
        usage = _Usage()
        feedback: str | None = None
        previous: str | None = None
        rejection: _Rejection | None = None

        for attempt in range(1, max_attempts + 1):
            stream_args: dict[str, Any] = {}
            if self._progress is not None:
                self._progress.attempt_started("review", attempt, max_attempts, chosen_model)
                stream_args["on_token"] = self._progress.token
                stream_args["on_thinking"] = self._progress.thinking
            try:
                output = self._agent.generate(
                    context,
                    model=None if chosen_model == self._config.reviewer_llm_model else chosen_model,
                    correction_feedback=feedback,
                    previous_response=previous,
                    **stream_args,
                )
            except LLMProviderError as exc:
                message = scrub(f"Reviewer provider call failed: {exc}")
                self._fail(
                    execution,
                    context.review_id,
                    iteration,
                    attempt,
                    usage,
                    _provider_category(exc),
                    message,
                    [{"path": "<provider>", "code": "provider_error", "message": message}],
                    cause=exc,
                )
            usage.add(output.response)
            previous = output.raw_content

            # The model that actually answered (a fallback model may have taken over) is the
            # one whose independence counts. A same-model answer under require_different is
            # a policy failure, not something a retry can correct.
            actual = assess_independence(
                self._config.reviewer_independence_policy,
                ModelIdentity(output.provider, output.model),
                engineering,
            )
            if actual.violation:
                self._fail(
                    execution,
                    context.review_id,
                    iteration,
                    attempt,
                    usage,
                    ReviewFailureCategory.INDEPENDENCE_POLICY_VIOLATION,
                    f"The independence policy '{actual.policy.value}' refuses the answer: "
                    f"{actual.reason}.",
                    [{"path": "<model>", "code": "independence", "message": actual.reason}],
                    event_type=AuditEventType.REVIEW_INDEPENDENCE_VIOLATION,
                    not_allowed=True,
                    independence=actual.to_record(),
                )

            with reported_step(
                self._progress,
                "review",
                f"Checking the Reviewer's answer of attempt {attempt}: JSON, schema, the files and "
                "criteria it cites, verdict rules",
            ) as checking:
                content, rejection = self._check(output, assembled, actual)
                if content is not None:
                    checking.result = _verdict_summary(content)
                else:
                    assert rejection is not None
                    checking.ok = False
                    checking.result = short_reason(rejection.feedback)
            if content is not None:
                with reported_step(
                    self._progress, "review", "Saving the review and its verdict"
                ) as saving:
                    done = self._complete(execution, assembled, output, content, attempt, usage)
                    saving.result = f"review saved as version {done.review_artefact.version}"
                return done

            assert rejection is not None
            feedback = rejection.feedback
            if self._progress is not None:
                self._progress.attempt_failed(
                    "review", attempt, max_attempts, short_reason(feedback)
                )
            if attempt < max_attempts:
                self._executions.record_retry(
                    execution, attempt=attempt, reason=feedback, details=rejection.errors
                )
                self._db.commit()

        assert rejection is not None
        self._fail(
            execution,
            context.review_id,
            iteration,
            max_attempts,
            usage,
            rejection.category,
            f"The Reviewer did not produce a valid review after {max_attempts} attempt(s) "
            f"({rejection.category.value}): {rejection.feedback}",
            rejection.errors,
        )

    def _check(
        self,
        output: ReviewerAgentOutput,
        assembled: AssembledReview,
        independence: IndependenceAssessment,
    ) -> tuple[dict[str, Any] | None, _Rejection | None]:
        """Parse, validate and guard one answer: (valid content, None) or (None, why not).

        Three layers, all of which must pass: the schema (existing validation layer), the
        consistency of the review with its own context, and the decision guardrails.
        """
        try:
            candidate = parse_review_output(output.raw_content)
        except ReviewOutputParseError as exc:
            return None, _Rejection(
                ReviewFailureCategory.INVALID_OUTPUT,
                [{"path": "<root>", "code": "malformed_json", "message": str(exc)}],
            )

        context = assembled.context
        # A wrong file reference that decides nothing is dropped, not sent back for a retry.
        candidate = repair_references(candidate, context)
        citations = check_artefact_citations(candidate, context)
        if citations:
            return None, _Rejection(
                ReviewFailureCategory.GUARDRAIL_VIOLATION, [v.to_dict() for v in citations]
            )
        # Provenance is the orchestration layer's, never the model's: whatever it wrote is gone.
        for key in PROVENANCE_FIELDS:
            candidate.pop(key, None)
        candidate.update(self._provenance(assembled, independence))
        result = self._validator.validate(
            ArtefactType.REVIEW_REPORT,
            candidate,
            ValidationContext(artefact_repository=self._artefacts),
        )
        if not result.valid:
            return None, _Rejection(
                ReviewFailureCategory.INVALID_OUTPUT, [e.to_dict() for e in result.errors]
            )

        content = ReviewArtefact.model_validate(candidate).model_dump(mode="json")
        violations = check_review_guardrails(
            content,
            ci_passed=context.ci.passed,
            ci_failed_required=context.ci.failed_required,
        ) + check_review_consistency(content, context)
        if violations:
            return None, _Rejection(
                ReviewFailureCategory.GUARDRAIL_VIOLATION, [v.to_dict() for v in violations]
            )
        return content, None

    @staticmethod
    def _provenance(
        assembled: AssembledReview, independence: IndependenceAssessment
    ) -> dict[str, Any]:
        """What the orchestration layer stamps on every review (see ``gtaf_factory.schemas.review``)."""
        context = assembled.context
        return {
            "schema_version": CURRENT_REVIEW_SCHEMA,
            "review_id": context.review_id,
            "workflow_id": context.workflow_id,
            "iteration": context.iteration,
            "source_story_id": str(assembled.story.artefact_id),
            "source_story_version": assembled.story.version,
            "source_design_id": str(assembled.design.artefact_id),
            "source_design_version": assembled.design.version,
            "source_engineering_run_id": context.engineering_run_id,
            "source_engineering_run_version": assembled.engineering_run.version,
            "source_ci_result_id": str(assembled.ci_result.artefact_id),
            "source_ci_result_version": assembled.ci_result.version,
            "independence": independence.to_record(),
        }

    def _complete(
        self,
        execution: AgentExecution,
        assembled: AssembledReview,
        output: ReviewerAgentOutput,
        content: dict[str, Any],
        attempts: int,
        usage: _Usage,
    ) -> ReviewRunResult:
        context = assembled.context
        review = self._persist(assembled, content, output, execution)
        # The model that actually answered (a fallback may have been used), not the setting.
        execution.model, execution.provider = output.model, output.provider
        execution.run_metadata = {
            **(execution.run_metadata or {}),
            "independence": content["independence"],
        }
        self._executions.complete(
            execution,
            output_artefact_ids=[review.artefact_id],
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            estimated_cost=usage.cost,
        )
        manifest = context.manifest.to_dict()
        self._event(
            assembled.story.workflow_id,
            AuditEventType.REVIEW_COMPLETED,
            "review_completed",
            context.iteration,
            artefact_id=str(review.artefact_id),
            artefact_version=review.version,
            execution_id=str(execution.execution_id),
            review_id=content["review_id"],
            schema_version=content["schema_version"],
            independence=content["independence"],
            decision=content["decision"],
            criteria=len(content["criteria_results"]),
            blocking_issues=len(content["blocking_issues"]),
            non_blocking_issues=len(content["non_blocking_issues"]),
            test_gaps=len(content["test_gaps"]),
            security_concerns=len(content["security_concerns"]),
            attempts=attempts,
            model=output.model,
            provider=output.provider,
            prompt_version=output.prompt_version,
            context_sha256=output.context_sha256,
            parent_ids=[str(p) for p in assembled.parent_ids],
            ci_result_artefact_id=context.ci.artefact_id,
            ci_result_version=context.ci.version,
            manifest=manifest,
        )
        self._db.commit()
        logger.info(
            "review completed workflow_id=%s iteration=%d decision=%s attempts=%d",
            context.workflow_id,
            context.iteration,
            content["decision"],
            attempts,
        )
        return ReviewRunResult(
            review_artefact=review,
            content=content,
            iteration=context.iteration,
            attempts=attempts,
            execution_id=execution.execution_id,
            manifest=manifest,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            estimated_cost=usage.cost,
        )

    def _persist(
        self,
        assembled: AssembledReview,
        content: dict[str, Any],
        output: ReviewerAgentOutput,
        execution: AgentExecution,
    ) -> Artefact:
        """A new version of the workflow's review lineage (one per workflow, like CI_RESULT).

        Parents are story, design, engineering run and CI result: the chain
        story -> design -> engineering run -> ci_result -> review is walkable in both
        directions with ``ArtefactService.get_parents`` / ``get_children``. The lineage ids are
        stored; the exact versions are in the REVIEW_COMPLETED event's manifest.
        """
        workflow_id = assembled.story.workflow_id
        common: dict[str, Any] = {
            "content": content,
            "produced_by": AGENT_TYPE,
            "status": ArtefactStatus.DRAFT,
            "model_provider": f"{output.provider}/{output.model}",
            "prompt_version": output.prompt_version,
            "execution_id": execution.execution_id,
            "actor_type": AuditActorType.AGENT,
            "parent_ids": assembled.parent_ids,
        }
        lineage = self._latest_review_lineage(workflow_id)
        if lineage is None:
            return self._artefacts.create(
                workflow_id=workflow_id, type=ArtefactType.REVIEW_REPORT, **common
            )
        return self._artefacts.create_version(lineage, **common)

    def _latest_review_lineage(self, workflow_id: uuid.UUID) -> uuid.UUID | None:
        reviews = [
            a
            for a in self._artefacts.get_for_workflow(workflow_id)
            if a.type is ArtefactType.REVIEW_REPORT
        ]
        if not reviews:
            return None
        return max(reviews, key=lambda a: (a.created_at, a.version)).artefact_id

    # -- refusals and failures -----------------------------------------------------------------

    def _require_same_ci(
        self, assembled: AssembledReview, gated_id: str | None, gated_version: int | None
    ) -> None:
        """The CI result in the context must be the very one the gate passed."""
        ci = assembled.context.ci
        if ci.artefact_id == gated_id and ci.version == gated_version:
            return
        self._refuse(
            ReviewInputError(
                "The CI result in the review context is not the one the CI gate passed "
                f"(context {ci.artefact_id} v{ci.version}, gate {gated_id} v{gated_version}).",
                ReviewFailureCategory.INPUT_ARTEFACT_ERROR,
                assembled.story.workflow_id,
                assembled.context.iteration,
            )
        )

    def _refuse(
        self,
        error: ReviewError,
        event_type: AuditEventType = AuditEventType.REVIEW_FAILED,
        **extra: Any,
    ) -> NoReturn:
        """Audit a review that did not start (fail closed), commit the record, and raise."""
        details = getattr(error, "details", None)
        if details:
            extra = {"details": default_redactor.redact_obj(details), **extra}
        self._event(
            error.workflow_id,
            event_type,
            "review_refused",
            error.iteration,
            actor=(AuditActorType.SYSTEM, PRECONDITION_ACTOR_ID),
            category=error.category.value,
            reason=default_redactor.redact(str(error)),
            **extra,
        )
        self._db.commit()
        raise error

    def _fail(
        self,
        execution: AgentExecution,
        review_id: str,
        iteration: int,
        attempts: int,
        usage: _Usage,
        category: ReviewFailureCategory,
        message: str,
        errors: list[dict[str, str]],
        cause: BaseException | None = None,
        *,
        event_type: AuditEventType = AuditEventType.REVIEW_FAILED,
        not_allowed: bool = False,
        **extra: Any,
    ) -> NoReturn:
        """Record a failed review (execution FAILED, its audit event), commit it, and raise.

        No review artefact exists and the workflow state is untouched: the previous valid
        state is intact for whoever handles the failure. ``not_allowed`` raises the policy
        error (``ReviewNotAllowedError``) instead of the generation error: nothing a retry
        could change.
        """
        message = scrub(message)
        execution.input_tokens = usage.input_tokens
        execution.output_tokens = usage.output_tokens
        execution.estimated_cost = usage.cost
        self._executions.fail(execution, error_message=f"{category.value}: {message}")
        self._event(
            execution.workflow_id,
            event_type,
            "review_failed",
            iteration,
            execution_id=str(execution.execution_id),
            review_id=review_id,
            category=category.value,
            attempts=attempts,
            errors=default_redactor.redact_obj(errors),
            **extra,
        )
        self._db.commit()
        logger.warning(
            "review failed workflow_id=%s iteration=%d category=%s attempts=%d",
            execution.workflow_id,
            iteration,
            category.value,
            attempts,
        )
        if not_allowed:
            raise ReviewNotAllowedError(
                message, category, execution.workflow_id, iteration
            ) from cause
        raise ReviewGenerationFailedError(
            message,
            category,
            execution.workflow_id,
            iteration,
            attempts,
            errors,
            retry_after=getattr(cause, "retry_after", None),
            transient=not isinstance(cause, LLMProviderError) or is_transient(cause),
        ) from cause

    def _event(
        self,
        workflow_id: uuid.UUID,
        event_type: AuditEventType,
        name: str,
        iteration: int | None,
        *,
        actor: tuple[AuditActorType, str] = (AuditActorType.AGENT, AGENT_TYPE),
        **metadata: Any,
    ) -> None:
        self._audit.record(
            workflow_id=workflow_id,
            event_type=event_type,
            actor_type=actor[0],
            actor_id=actor[1],
            metadata={
                "event": name,
                "workflow_id": str(workflow_id),
                "iteration": iteration,
                **metadata,
            },
        )


def run_review(
    db: Session,
    workflow_id: uuid.UUID,
    iteration: int | None = None,
    *,
    diff_source: DiffSource,
    llm: LLMProvider | None = None,
    config: Settings = default_settings,
    gate_policy: GatePolicy = GatePolicy(),  # noqa: B008 - frozen, immutable default
    policy: PolicyEngine | None = None,
) -> ReviewRunResult:
    """Review the engineering change of ``iteration`` of ``workflow_id``; the review graph node's call.

    ``llm`` defaults to the provider built from the Reviewer's own settings
    (``reviewer_llm_provider`` / ``reviewer_llm_model``). ``diff_source`` supplies the diff (the
    Reviewer itself has no repository access). Raises ``ReviewNotAllowedError`` when the CI gate
    has not passed or the workflow is not in ``REVIEW_RUNNING``, ``ReviewInputError`` when an
    input is missing, ``ReviewGenerationFailedError`` when no acceptable review was produced.
    Changes no workflow state.
    """
    agent = ReviewerAgent(
        llm or build_reviewer_llm_provider(config), temperature=config.reviewer_temperature
    )
    service = ReviewService(
        db, agent, diff_source, config=config, gate_policy=gate_policy, policy=policy
    )
    return service.run(workflow_id, iteration)
