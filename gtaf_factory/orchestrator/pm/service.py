"""PM Agent orchestration service.

``PMAgentService`` is the orchestration-layer glue described in
docs/architecture.md §1.1/§1.2: it invokes the (DB-free) ``PMAgent``,
runs its output through the existing ``ArtefactValidator``, persists
valid artefacts through ``ArtefactService``, and records execution/audit
history through ``AgentExecutionService``. Required flow:

    Input -> PMAgent -> Structured Output -> Schema Validation
          -> Reference Validation -> Valid? -> persist / structured errors

The PM Agent module itself (``gtaf_factory.agents.pm``) never sees a ``Session`` —
this service is the only place that composes agent output with
persistence, consistent with "Agents Never: Access the database
directly" (docs/architecture.md §1.2).
"""

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from typing import Any, NoReturn

from sqlalchemy.orm import Session

from gtaf_factory.agents.pm.agent import AGENT_TYPE, PMAgent, PMAgentOutput
from gtaf_factory.agents.pm.input import (
    PMAgentInput,
    PMRevisionContext,
    ProblemStatementInput,
    RepoProfileContext,
)
from gtaf_factory.database.config import Settings
from gtaf_factory.database.config import settings as default_settings
from gtaf_factory.database.models.agent_execution import AgentExecution
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.factory_common.logging_setup import in_stage
from gtaf_factory.factory_common.progress import ProgressSink, short_reason
from gtaf_factory.integrations.llm.exceptions import LLMProviderError
from gtaf_factory.integrations.llm.types import LLMResponse
from gtaf_factory.orchestrator.agent_executions.llm_retry import LLMCallOutcome, call_with_retry
from gtaf_factory.orchestrator.agent_executions.llm_retry import (
    is_transient as is_transient_llm_error,
)
from gtaf_factory.orchestrator.agent_executions.service import AgentExecutionService
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.pm.exceptions import (
    InvalidWorkflowStateError,
    PMGenerationFailedError,
    WorkflowNotFoundError,
)
from gtaf_factory.orchestrator.pm.parsing import PMOutputParseError, parse_pm_output
from gtaf_factory.orchestrator.repo_profile.context import pinned_grounding
from gtaf_factory.orchestrator.state_machine.audit import make_audit_listener
from gtaf_factory.orchestrator.state_machine.exceptions import InvalidWorkflowTransitionError
from gtaf_factory.orchestrator.state_machine.machine import WorkflowStateMachine
from gtaf_factory.orchestrator.transient import record_pause
from gtaf_factory.orchestrator.validation import (
    ArtefactValidator,
    ValidationContext,
    ValidationResult,
)
from gtaf_factory.policy_engine import PolicyEngine


def _cost(usd: float | None) -> Decimal | None:
    return None if usd is None else Decimal(str(usd))


class _Spent:
    """Tokens and cost of every attempt of one run, failed ones included."""

    def __init__(self) -> None:
        self.input_tokens: int | None = None
        self.output_tokens: int | None = None
        self.cost: Decimal | None = None

    def add(self, response: LLMResponse) -> None:
        if response.usage.input_tokens is not None:
            self.input_tokens = (self.input_tokens or 0) + response.usage.input_tokens
        if response.usage.output_tokens is not None:
            self.output_tokens = (self.output_tokens or 0) + response.usage.output_tokens
        if response.estimated_cost_usd is not None:
            self.cost = (self.cost or Decimal(0)) + _cost(response.estimated_cost_usd)  # type: ignore[operator]


@dataclass(frozen=True, slots=True)
class PMRunResult:
    """Everything a caller needs after a successful PM Agent run."""

    opportunity_artefact: Artefact
    user_story_artefact: Artefact
    attempts: int


class PMAgentService:
    """Runs the PM Agent for a workflow and persists its validated output."""

    def __init__(
        self,
        db: Session,
        llm_agent: PMAgent,
        config: Settings = default_settings,
        *,
        policy: PolicyEngine | None = None,
        sleep: Callable[[float], None] = time.sleep,
        progress: ProgressSink | None = None,
    ) -> None:
        self._db = db
        # Optional observer (a front-end). With one, the answer is streamed and reported to it;
        # without, the run is exactly what it always was.
        self._progress = progress
        self._agent = llm_agent
        self._config = config
        self._policy = policy
        self._sleep = sleep
        self._artefacts = ArtefactService(db)
        self._executions = AgentExecutionService(db)
        self._validator = ArtefactValidator()

    @in_stage("pm")
    def run(
        self,
        workflow_id: uuid.UUID,
        input_data: PMAgentInput,
        research_artefact_id: uuid.UUID,
        revision: PMRevisionContext | None = None,
        previous_opportunity_artefact_id: uuid.UUID | None = None,
        previous_user_story_artefact_id: uuid.UUID | None = None,
        repo_profile: RepoProfileContext | None = None,
    ) -> PMRunResult:
        """Run the PM Agent for ``workflow_id`` and persist its validated output.

        ``repo_profile``, when given, is the PM slice of the target repository's generated profile.
        It is shown to the agent as reference data, and the execution's ``run_metadata`` records
        which stored profile it was (``repo_profile``: id, commit SHA, versions), so it can always
        be said what the agent saw. It never replaces or alters the input.

        ``research_artefact_id`` is the already-persisted artefact whose
        UUID becomes ``source_research_ids`` on the generated artefacts
        (the workflow's initial problem-statement artefact for a
        ``ProblemStatementInput``, or a validated Research artefact's row
        for a ``ResearchArtefactInput`` — see orchestrator/pm/README.md).
        It must belong to ``workflow_id``; the artefact store enforces
        this when parent artefacts are attached. The original input is
        always used unchanged, even on a revision run — a revision
        supplements it (see ``PMRevisionContext``), it never replaces it,
        so the traceability chain back to the original problem/research
        is identical before and after a revision (the source research
        references are kept).

        Transitions the workflow NEW -> PM_RUNNING (a first run) or
        AWAITING_PRODUCT_APPROVAL -> PM_RUNNING (a revision run, see
        ``gtaf_factory.orchestrator.state_machine.transitions``) for the duration of
        the run, then PM_RUNNING -> AWAITING_PRODUCT_APPROVAL on success
        or PM_RUNNING -> FAILED if every retry attempt is exhausted.

        Passing ``revision`` (with both previous-artefact ids) switches
        persistence from creating brand-new artefact lineages to creating
        the *next version* of the existing opportunity/story lineages
        (``ArtefactService.create_version``) — a revision never overwrites
        the previous User Story; it becomes a new artefact version under
        the existing artefact versioning design. All three of ``revision``,
        ``previous_opportunity_artefact_id``, and
        ``previous_user_story_artefact_id`` must be supplied together for
        a revision run, or all omitted for a first run.
        """
        is_revision = revision is not None
        _check_revision_arguments(
            is_revision, previous_opportunity_artefact_id, previous_user_story_artefact_id
        )

        workflow = self._require_workflow(workflow_id)
        last_valid_state = workflow.current_state.value
        self._enter_pm_running(workflow, is_revision=is_revision)
        execution = self._start_execution(
            workflow_id, research_artefact_id, is_revision=is_revision, repo_profile=repo_profile
        )

        max_attempts = self._config.pm_max_validation_retries + 1
        last_opportunity_errors: ValidationResult | None = None
        last_user_story_errors: ValidationResult | None = None
        correction_feedback: str | None = None
        previous_response: str | None = None

        self._step_start(
            "Preparing what the PM Agent will read: the request and the repository profile"
        )
        self._step_end(_input_summary(input_data, repo_profile, revision))

        # With a repository profile the story is held to it: cited facts exist, the request is
        # split into requirements and every ambiguous sentence of it is asked about. Without one
        # the agent works from the request alone and only the schema is checked.
        grounding = pinned_grounding(self._db, workflow_id)[0] if repo_profile is not None else None
        request_text = _request_text(input_data) if repo_profile is not None else None
        spent = _Spent()

        def reject(what: str, feedback: str) -> None:
            self._reject(what, feedback, execution, attempt, max_attempts, spent, last_valid_state)

        for attempt in range(1, max_attempts + 1):
            outcome = LLMCallOutcome()
            try:
                output = call_with_retry(
                    partial(
                        self._agent.generate,
                        input_data,
                        correction_feedback=correction_feedback,
                        revision_context=revision,
                        previous_response=previous_response,
                        repo_profile=repo_profile,
                        **self._begin_attempt(attempt, max_attempts),
                    ),
                    executions=self._executions,
                    execution=execution,
                    outcome=outcome,
                    policy=self._policy,
                    sleep=self._sleep,
                )
            except LLMProviderError as exc:
                self._provider_failed(
                    exc, outcome, workflow, execution, spent, last_valid_state, attempt
                )
            spent.add(output.response)
            previous_response = output.raw_content

            self._step_start(
                f"Checking the answer of attempt {attempt}: JSON, schemas, grounding, "
                "request coverage"
            )
            try:
                parsed = parse_pm_output(output.raw_content)
            except PMOutputParseError as exc:
                last_opportunity_errors = None
                last_user_story_errors = None
                correction_feedback = str(exc)
                reject("not usable", correction_feedback)
                continue

            opportunity_result = self._validator.validate(
                ArtefactType.PRODUCT_OPPORTUNITY,
                _opportunity_content(parsed.opportunity, research_artefact_id),
            )
            if not opportunity_result.valid:
                last_opportunity_errors = opportunity_result
                last_user_story_errors = None
                correction_feedback = _format_errors("opportunity", opportunity_result)
                reject("the opportunity was rejected", correction_feedback)
                continue

            # The opportunity is structurally valid but not yet persisted,
            # so it has no artefact UUID yet — the user story's
            # source_opportunity_ids must reference that UUID (schema
            # contract: "Artefact.artefact_id, UUIDs"), not the human-
            # readable opportunity_id the model produced. Persist the
            # opportunity first, then substitute its real UUID before
            # validating/persisting the story.
            # The opportunity and the story are one unit: if the story is then rejected, the
            # opportunity is rolled back with it, so a failed attempt never leaves a valid-looking
            # artefact behind (and a revision never leaves the opportunity a version ahead).
            savepoint = self._db.begin_nested()
            opportunity_artefact = self._persist_opportunity(
                workflow_id,
                parsed.opportunity,
                output,
                research_artefact_id,
                execution.execution_id,
                previous_opportunity_artefact_id,
            )

            story_content = _story_content(
                parsed.user_story, opportunity_artefact, research_artefact_id
            )
            story_result = self._validator.validate(
                ArtefactType.USER_STORY,
                story_content,
                ValidationContext(
                    artefact_repository=self._artefacts,
                    grounding=grounding,
                    request_text=request_text,
                    request_coverage=repo_profile is not None,
                    strict=attempt < max_attempts,
                ),
            )
            if not story_result.valid:
                savepoint.rollback()
                last_user_story_errors = story_result
                correction_feedback = _format_errors("user_story", story_result)
                reject("the user story was rejected", correction_feedback)
                continue

            criteria = len(story_content.get("acceptance_criteria") or [])
            self._step_end(f"accepted: {criteria} acceptance criteria")
            self._step_start("Saving the opportunity and the user story")
            user_story_artefact = self._persist_user_story(
                workflow_id,
                story_content,
                opportunity_artefact,
                output,
                execution.execution_id,
                previous_user_story_artefact_id,
            )
            savepoint.commit()
            self._step_end(f"story {story_content.get('story_id', '?')} saved")
            return self._finish(
                workflow, execution, spent, opportunity_artefact, user_story_artefact, attempt
            )

        # Every attempt failed structural/referential validation (or
        # parsing) — record the terminal failure and move the workflow to
        # FAILED rather than leaving it stuck in PM_RUNNING.
        self._transition(workflow, WorkflowState.FAILED)
        raise PMGenerationFailedError(
            f"PM Agent did not produce a valid opportunity/user story after "
            f"{max_attempts} attempt(s).",
            attempts=max_attempts,
            opportunity_errors=last_opportunity_errors,
            user_story_errors=last_user_story_errors,
            category="SCHEMA_VALIDATION",
        )

    # -- internal helpers ----------------------------------------------------

    def _start_execution(
        self,
        workflow_id: uuid.UUID,
        research_artefact_id: uuid.UUID,
        *,
        is_revision: bool,
        repo_profile: RepoProfileContext | None,
    ) -> AgentExecution:
        """Open the execution record; it names the repository profile the agent was shown."""
        run_metadata: dict[str, Any] = {"purpose": "revision" if is_revision else "initial"}
        if repo_profile is not None and repo_profile.reference:
            run_metadata["repo_profile"] = dict(repo_profile.reference)
        return self._executions.start(
            workflow_id=workflow_id,
            agent_type=AGENT_TYPE,
            model=self._config.llm_model,
            provider=self._config.llm_provider,
            input_artefact_ids=[research_artefact_id],
            run_metadata=run_metadata,
        )

    def _provider_failed(
        self,
        exc: LLMProviderError,
        outcome: LLMCallOutcome,
        workflow: Workflow,
        execution: AgentExecution,
        spent: _Spent,
        last_valid_state: str,
        attempt: int,
    ) -> NoReturn:
        """Record a provider failure and raise.

        A provider failure is not a validation problem the model can correct: transient ones were
        already retried (bounded, with backoff). A temporary one (outage, timeout, rate limit) then
        *pauses* the run in PM_RUNNING, resumable; one a retry cannot cure (a rejected key or
        request) fails the workflow.
        """
        category = outcome.category or "LLM_API_ERROR"
        temporary = is_transient_llm_error(exc)
        self._executions.fail(
            execution,
            error_message=f"{category}: {exc}",
            category=category,
            attempts=outcome.attempts,
            input_tokens=spent.input_tokens,
            output_tokens=spent.output_tokens,
            estimated_cost=spent.cost,
            details={
                "retries_exhausted": outcome.retries_exhausted,
                "stage": "pm_run",
                "last_valid_state": last_valid_state,
                "paused": temporary,
            },
        )
        if temporary:
            record_pause(
                self._db,
                workflow,
                stage="pm",
                category=category,
                message=f"the model provider did not answer: {exc}",
                actor_id=AGENT_TYPE,
                attempts=outcome.attempts,
                diagnostics={"exception": type(exc).__name__, "message": str(exc)},
            )
        else:
            self._transition(workflow, WorkflowState.FAILED)
        raise PMGenerationFailedError(
            f"PM Agent provider call failed: {exc}",
            attempts=attempt,
            opportunity_errors=None,
            user_story_errors=None,
            category=category,
            paused=temporary,
        ) from exc

    def _reject(
        self,
        what: str,
        feedback: str,
        execution: AgentExecution,
        attempt: int,
        max_attempts: int,
        spent: _Spent,
        last_valid_state: str,
    ) -> None:
        """Report a rejected answer and record the retry (or the final failure)."""
        self._step_end(f"{what}: {short_reason(feedback)}", ok=False)
        self._record_retry_or_fail(
            execution, attempt, max_attempts, feedback, spent, last_valid_state
        )

    def _finish(
        self,
        workflow: Workflow,
        execution: AgentExecution,
        spent: _Spent,
        opportunity_artefact: Artefact,
        user_story_artefact: Artefact,
        attempt: int,
    ) -> PMRunResult:
        """Close the execution and hand the story to the product approval gate."""
        self._executions.complete(
            execution,
            output_artefact_ids=[
                opportunity_artefact.artefact_id,
                user_story_artefact.artefact_id,
            ],
            input_tokens=spent.input_tokens,
            output_tokens=spent.output_tokens,
            estimated_cost=spent.cost,
        )
        self._transition(workflow, WorkflowState.AWAITING_PRODUCT_APPROVAL)
        return PMRunResult(
            opportunity_artefact=opportunity_artefact,
            user_story_artefact=user_story_artefact,
            attempts=attempt,
        )

    def _persist_opportunity(
        self,
        workflow_id: uuid.UUID,
        opportunity_content: dict,
        output: PMAgentOutput,
        research_artefact_id: uuid.UUID,
        execution_id: uuid.UUID,
        previous_opportunity_artefact_id: uuid.UUID | None,
    ) -> Artefact:
        content = dict(opportunity_content)
        content["source_research_ids"] = _resolve_research_ids(
            opportunity_content.get("source_research_ids"), research_artefact_id
        )
        if previous_opportunity_artefact_id is not None:
            return self._artefacts.create_version(
                artefact_id=previous_opportunity_artefact_id,
                content=content,
                produced_by=AGENT_TYPE,
                model_provider=f"{output.provider}/{output.model}",
                prompt_version=output.prompt_version,
                execution_id=execution_id,
                actor_type=AuditActorType.AGENT,
            )
        return self._artefacts.create(
            workflow_id=workflow_id,
            type=ArtefactType.PRODUCT_OPPORTUNITY,
            content=content,
            produced_by=AGENT_TYPE,
            parent_ids=[research_artefact_id],
            model_provider=f"{output.provider}/{output.model}",
            prompt_version=output.prompt_version,
            execution_id=execution_id,
            actor_type=AuditActorType.AGENT,
        )

    def _persist_user_story(
        self,
        workflow_id: uuid.UUID,
        story_content: dict,
        opportunity_artefact: Artefact,
        output: PMAgentOutput,
        execution_id: uuid.UUID,
        previous_user_story_artefact_id: uuid.UUID | None,
    ) -> Artefact:
        if previous_user_story_artefact_id is not None:
            return self._artefacts.create_version(
                artefact_id=previous_user_story_artefact_id,
                content=story_content,
                produced_by=AGENT_TYPE,
                model_provider=f"{output.provider}/{output.model}",
                prompt_version=output.prompt_version,
                execution_id=execution_id,
                actor_type=AuditActorType.AGENT,
            )
        return self._artefacts.create(
            workflow_id=workflow_id,
            type=ArtefactType.USER_STORY,
            content=story_content,
            produced_by=AGENT_TYPE,
            parent_ids=[opportunity_artefact.artefact_id],
            model_provider=f"{output.provider}/{output.model}",
            prompt_version=output.prompt_version,
            execution_id=execution_id,
            actor_type=AuditActorType.AGENT,
        )

    def _begin_attempt(self, attempt: int, max_attempts: int) -> dict[str, Any]:
        """Tell the observer an attempt starts; the keyword arguments that make the agent stream."""
        if self._progress is None:
            return {}
        self._progress.attempt_started("pm", attempt, max_attempts, self._config.llm_model)
        return {"on_token": self._progress.token, "on_thinking": self._progress.thinking}

    def _step_start(self, text: str) -> None:
        """Tell the observer a concrete step begins (nothing happens without one)."""
        if self._progress is not None:
            self._progress.step_started("pm", text)

    def _step_end(self, result: str | None = None, *, ok: bool = True) -> None:
        """Tell the observer the step ended, with what came out of it."""
        if self._progress is not None:
            self._progress.step_finished("pm", result, ok=ok)

    def _record_retry_or_fail(
        self,
        execution: AgentExecution,
        attempt: int,
        max_attempts: int,
        reason: str,
        spent: _Spent,
        last_valid_state: str,
    ) -> None:
        if self._progress is not None:
            self._progress.attempt_failed("pm", attempt, max_attempts, short_reason(reason))
        if attempt < max_attempts:
            self._executions.record_retry(execution, attempt=attempt, reason=reason)
        else:
            self._executions.fail(
                execution,
                error_message=reason,
                category="SCHEMA_VALIDATION",
                attempts=attempt,
                input_tokens=spent.input_tokens,
                output_tokens=spent.output_tokens,
                estimated_cost=spent.cost,
                details={"stage": "pm_run", "last_valid_state": last_valid_state},
            )

    def _require_workflow(self, workflow_id: uuid.UUID) -> Workflow:
        workflow = self._db.get(Workflow, workflow_id)
        if workflow is None:
            raise WorkflowNotFoundError(workflow_id)
        return workflow

    def _enter_pm_running(self, workflow: Workflow, is_revision: bool) -> None:
        """Move ``workflow`` into ``PM_RUNNING`` if it isn't already there.

        A first run starts from ``NEW``. A revision run starts from
        ``AWAITING_PRODUCT_APPROVAL`` (the state
        ``WorkflowService.request_product_revision`` already transitioned
        the workflow to before calling this service — see
        ``gtaf_factory.orchestrator.state_machine.transitions``'s ``AWAITING_PRODUCT_
        APPROVAL -> PM_RUNNING`` entry). Rejecting a first run attempted
        from ``AWAITING_PRODUCT_APPROVAL`` (and vice versa) catches a
        caller passing an inconsistent ``revision``/state combination
        rather than silently reusing whichever path happens to validate.
        """
        if workflow.current_state == WorkflowState.PM_RUNNING:
            return
        expected_state = (
            WorkflowState.AWAITING_PRODUCT_APPROVAL if is_revision else WorkflowState.NEW
        )
        if workflow.current_state != expected_state:
            raise InvalidWorkflowStateError(
                f"PM Agent {'revision' if is_revision else 'run'} requires the workflow to be "
                f"in {expected_state} (or already PM_RUNNING), found {workflow.current_state}.",
                workflow_id=workflow.workflow_id,
            )
        self._transition(workflow, WorkflowState.PM_RUNNING)

    def _transition(self, workflow: Workflow, target_state: WorkflowState) -> None:
        machine = WorkflowStateMachine()
        machine.add_listener(make_audit_listener(self._db, actor_type=AuditActorType.SYSTEM))
        try:
            machine.transition(self._db, workflow, target_state)
        except InvalidWorkflowTransitionError as exc:
            raise InvalidWorkflowStateError(str(exc), workflow_id=workflow.workflow_id) from exc


def _request_text(input_data: PMAgentInput) -> str:
    """The user's own words, for the checks that compare the story with them."""
    if isinstance(input_data, ProblemStatementInput):
        files = input_data.attachments.own_words if input_data.attachments else None
        parts = (input_data.title, input_data.description, input_data.context, files)
        return "\n".join(p for p in parts if p)
    return "\n".join([input_data.problem, *input_data.opportunities])


def _input_summary(
    input_data: PMAgentInput,
    repo_profile: RepoProfileContext | None,
    revision: PMRevisionContext | None,
) -> str:
    """What the PM Agent is given, in one line, with counts only (the request's own words are not
    quoted: they can be in any script and the line is shown in a live panel)."""
    if isinstance(input_data, ProblemStatementInput):
        size = len(input_data.title) + len(input_data.description) + len(input_data.context or "")
        request = f"your request ({size:,} characters)"
        if input_data.attachments is not None:
            count = input_data.attachments.count
            request += f" and {count} attached file{'' if count == 1 else 's'}"
    else:
        request = f"research {input_data.research_id}"
    if revision is not None:
        request += f" and your revision comment ({len(revision.revision_comment):,} characters)"
    if repo_profile is None:
        return f"{request}; no repository profile, so the agent works from the request alone"
    languages = ", ".join(repo_profile.languages) or "none detected"
    return (
        f"{request}; the profile of {repo_profile.project_path} at {repo_profile.commit_sha[:8]} "
        f"({len(repo_profile.features)} known features, languages: {languages}, "
        f"{len(repo_profile.grounding):,} characters of measured facts)"
    )


def _format_errors(label: str, result: ValidationResult) -> str:
    lines = [f"{label}: {err.path} [{err.code}] {err.message}" for err in result.errors]
    return "\n".join(lines)


def _resolve_research_ids(
    _model_supplied_ids: object, research_artefact_id: uuid.UUID
) -> list[str]:
    """Return the real, already-persisted research artefact UUID as a single-item list.

    The model is only ever given one research artefact's human-readable
    ID (or none) and is instructed never to invent another — so the
    orchestration layer, not the model, is the source of truth for which
    UUID(s) actually get cited: whatever human-readable ID(s) the model
    echoed back are discarded in favour of the one real artefact it was
    actually shown, closing off any path for a hallucinated ID to reach
    reference validation. An input with no research backing at all uses
    ``ProblemStatementInput``, whose backing artefact row still exists
    (see ``gtaf_factory.orchestrator.pm.service.PMAgentService.run`` docstring), so
    this is always exactly one real id, never fabricated.
    """
    del _model_supplied_ids
    return [str(research_artefact_id)]


def _check_revision_arguments(
    is_revision: bool,
    previous_opportunity_artefact_id: uuid.UUID | None,
    previous_user_story_artefact_id: uuid.UUID | None,
) -> None:
    """A revision run names both previous artefacts; a first run names neither."""
    if is_revision != (previous_opportunity_artefact_id is not None) or is_revision != (
        previous_user_story_artefact_id is not None
    ):
        raise ValueError(
            "revision, previous_opportunity_artefact_id, and "
            "previous_user_story_artefact_id must all be supplied together, "
            "or all omitted."
        )


def _story_content(
    user_story: dict[str, Any], opportunity_artefact: Artefact, research_artefact_id: uuid.UUID
) -> dict[str, Any]:
    """The model's story with the links the orchestrator owns: the stored opportunity's UUID and
    the research artefact that is cited."""
    story_content = dict(user_story)
    story_content["source_opportunity_ids"] = [str(opportunity_artefact.artefact_id)]
    story_content["source_research_ids"] = _resolve_research_ids(
        user_story.get("source_research_ids"), research_artefact_id
    )
    return story_content


def _opportunity_content(
    opportunity: dict[str, Any], research_artefact_id: uuid.UUID
) -> dict[str, Any]:
    """The model's opportunity with the research artefact the orchestrator cites.

    The orchestration layer, not the model, owns which research artefact is cited (see
    ``_resolve_research_ids``). It is resolved before validation: a problem-statement prompt tells
    the model to leave this list empty, which the schema would otherwise reject.
    """
    return {
        **opportunity,
        "source_research_ids": _resolve_research_ids(
            opportunity.get("source_research_ids"), research_artefact_id
        ),
    }
