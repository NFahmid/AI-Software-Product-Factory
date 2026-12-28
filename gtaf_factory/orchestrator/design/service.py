"""Design Agent orchestration, validation, persistence, and traceability."""

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from typing import Any, NoReturn

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.agents.common.project_context import ProjectContext
from gtaf_factory.agents.design import (
    AGENT_TYPE,
    DesignAgent,
    DesignAgentInput,
    DesignContext,
    DesignRevisionContext,
)
from gtaf_factory.agents.repo_profile.grounding import render_grounding
from gtaf_factory.database.config import Settings
from gtaf_factory.database.config import settings as default_settings
from gtaf_factory.database.models.agent_execution import AgentExecution
from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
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
from gtaf_factory.orchestrator.attachments.service import request_attachments
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.design.exceptions import (
    DesignGenerationFailedError,
    DesignWorkflowError,
)
from gtaf_factory.orchestrator.design.markdown import render_design_markdown
from gtaf_factory.orchestrator.design.parsing import DesignOutputParseError, parse_design_output
from gtaf_factory.orchestrator.investigation import InvestigationResult, InvestigationService
from gtaf_factory.orchestrator.repo_profile.context import pinned_context
from gtaf_factory.orchestrator.repo_profile.references import pinned_style, references_for
from gtaf_factory.orchestrator.request_text import request_text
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
from gtaf_factory.schemas.design import DesignArtefact

#: The existing files closest to the story, shown to the Design Agent (characters).
DESIGN_REFERENCE_FILES_MAX_CHARS = 12_000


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
        cost = _cost(response.estimated_cost_usd)
        if cost is not None:
            self.cost = (self.cost or Decimal(0)) + cost


@dataclass(frozen=True, slots=True)
class DesignRunResult:
    """Validated Design output returned to a future workflow node."""

    design_artefact: Artefact
    content: dict[str, Any]
    markdown: str
    attempts: int


class DesignAgentService:
    """Run the Design Agent for one human-approved User Story."""

    def __init__(
        self,
        db: Session,
        llm_agent: DesignAgent,
        config: Settings = default_settings,
        *,
        policy: PolicyEngine | None = None,
        sleep: Callable[[float], None] = time.sleep,
        progress: ProgressSink | None = None,
        investigation: InvestigationService | None = None,
    ) -> None:
        self._db = db
        #: Reads the code the story is about before the design (None: Design works as before).
        self._investigation = investigation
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

    @in_stage("design")
    def run(
        self,
        workflow_id: uuid.UUID,
        user_story_artefact_id: uuid.UUID,
        context: DesignContext | None = None,
        revision: DesignRevisionContext | None = None,
    ) -> DesignRunResult:
        """Generate, validate, render, and persist one Design artefact.

        With ``revision`` (a person sent the previous design back at the design gate) the workflow
        is already ``DESIGN_RUNNING`` (``WorkflowService.request_design_revision`` moved it), the
        agent is shown the previous design and the person's comment, and the result is stored as
        the next version of the same Design, never as a second Design.
        """
        context = context or DesignContext()
        workflow = self._require_approved_workflow(workflow_id, revising=revision is not None)
        last_valid_state = workflow.current_state.value
        story = self._require_story(workflow_id, user_story_artefact_id)
        context_ids = self._validate_context(workflow_id, context)

        if revision is None and workflow.current_state is not WorkflowState.DESIGN_RUNNING:
            self._transition(workflow, WorkflowState.DESIGN_RUNNING)
        # The same pinned profile the PM saw (database only; nothing is fetched).
        project = pinned_context(self._db, workflow_id, "design")
        # The profile's measured look: the design's ui_consistency is checked against it, and the
        # existing files closest to the story are shown to the agent to design within.
        design_style = pinned_style(self._db, workflow_id)
        references = references_for(
            self._db, workflow_id, story.content, None, DESIGN_REFERENCE_FILES_MAX_CHARS
        )
        found = self._investigate(workflow_id, story, project) if revision is None else None
        execution = self._executions.start(
            workflow_id=workflow_id,
            agent_type=AGENT_TYPE,
            model=self._config.llm_model,
            provider=self._config.llm_provider,
            input_artefact_ids=[story.artefact_id, *context_ids],
            run_metadata=(
                {
                    **({"repo_profile": project.reference()} if project is not None else {}),
                    **({"purpose": "revision"} if revision is not None else {}),
                    **({"investigation": found.run_metadata()} if found is not None else {}),
                }
                or None
            ),
        )
        input_data = DesignAgentInput(
            story=story.content,
            source_story_id=story.artefact_id,
            source_story_version=story.version,
            context=context,
            project_context=project,
            reference_files=references.text,
            investigation=found.text if found is not None else "",
            revision=revision,
            attachments=request_attachments(self._db, workflow_id),
        )
        max_attempts = self._config.design_max_validation_retries + 1
        correction_feedback: str | None = None
        previous_response: str | None = None
        last_result: ValidationResult | None = None

        spent = _Spent()
        for attempt in range(1, max_attempts + 1):
            outcome = LLMCallOutcome()
            try:
                output = call_with_retry(
                    partial(
                        self._agent.generate,
                        input_data,
                        correction_feedback=correction_feedback,
                        previous_response=previous_response,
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
            try:
                candidate = parse_design_output(output.raw_content)
            except DesignOutputParseError as exc:
                correction_feedback = str(exc)
                self._record_retry_or_fail(
                    execution, attempt, max_attempts, correction_feedback, spent, last_valid_state
                )
                if attempt == max_attempts:
                    self._transition(workflow, WorkflowState.FAILED)
                    raise DesignGenerationFailedError(
                        "Design Agent did not return valid JSON.", attempt
                    ) from exc
                continue

            candidate.update(
                {
                    "source_story_id": str(story.artefact_id),
                    "source_story_version": story.version,
                    "source_artefact_ids": [str(value) for value in context_ids],
                }
            )
            if isinstance(candidate.get("ui_consistency"), dict) and project is not None:
                # Which profile the design was checked against is recorded by the system.
                candidate["ui_consistency"]["design_system_reference"] = {
                    "profile_id": project.profile_id,
                    "commit_sha": project.commit_sha,
                }
            result = self._validator.validate(
                ArtefactType.DESIGN,
                candidate,
                ValidationContext(
                    artefact_repository=self._artefacts,
                    source_story=story.content,
                    expected_source_story_id=str(story.artefact_id),
                    expected_source_story_version=story.version,
                    design_style=design_style,
                ),
            )
            if not result.valid:
                last_result = result
                correction_feedback = _format_errors(result)
                self._record_retry_or_fail(
                    execution, attempt, max_attempts, correction_feedback, spent, last_valid_state
                )
                if attempt < max_attempts:
                    continue
                self._transition(workflow, WorkflowState.FAILED)
                raise DesignGenerationFailedError(
                    f"Design Agent did not produce a valid design after {attempt} attempt(s).",
                    attempt,
                    validation_errors=last_result,
                )

            content = DesignArtefact.model_validate(candidate).model_dump(mode="json")
            design = self._save_design(
                workflow_id,
                content,
                [story.artefact_id, *context_ids],
                output,
                execution,
                revision,
            )
            self._executions.complete(
                execution,
                output_artefact_ids=[design.artefact_id],
                input_tokens=spent.input_tokens,
                output_tokens=spent.output_tokens,
                estimated_cost=spent.cost,
            )
            self._transition(workflow, WorkflowState.DESIGN_COMPLETE)
            return DesignRunResult(
                design_artefact=design,
                content=content,
                markdown=render_design_markdown(
                    content, story=story.content, artefact_version=design.version
                ),
                attempts=attempt,
            )

        raise AssertionError("Design retry loop exited without returning or raising")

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

        Transient failures were retried (bounded, with backoff) before this point. A temporary one
        then *pauses* the run in DESIGN_RUNNING (resumable); one a retry cannot cure (a rejected
        key or request) fails the workflow.
        """
        category = outcome.category or "LLM_API_ERROR"
        temporary = is_transient_llm_error(exc)
        self._fail(
            execution,
            workflow,
            f"{category}: {exc}",
            category=category,
            attempts=outcome.attempts,
            spent=spent,
            last_valid_state=last_valid_state,
            retries_exhausted=outcome.retries_exhausted,
            pause=temporary,
        )
        if temporary:
            record_pause(
                self._db,
                workflow,
                stage="design",
                category=category,
                message=f"the model provider did not answer: {exc}",
                actor_id=AGENT_TYPE,
                attempts=outcome.attempts,
                diagnostics={"exception": type(exc).__name__, "message": str(exc)},
            )
        raise DesignGenerationFailedError(
            "Design Agent provider call failed.",
            attempt,
            category=category,
            paused=temporary,
        ) from exc

    def _save_design(
        self,
        workflow_id: uuid.UUID,
        content: dict[str, Any],
        parents: list[uuid.UUID],
        output: Any,
        execution: AgentExecution,
        revision: DesignRevisionContext | None,
    ) -> Artefact:
        """A new Design, or on a revision the next version of the same one."""
        if revision is None:
            return self._artefacts.create(
                workflow_id=workflow_id,
                type=ArtefactType.DESIGN,
                content=content,
                produced_by=AGENT_TYPE,
                status=ArtefactStatus.DRAFT,
                parent_ids=parents,
                model_provider=f"{output.provider}/{output.model}",
                prompt_version=output.prompt_version,
                execution_id=execution.execution_id,
                actor_type=AuditActorType.AGENT,
            )
        return self._artefacts.create_version(
            revision.design_artefact_id,
            content,
            produced_by=AGENT_TYPE,
            status=ArtefactStatus.DRAFT,
            model_provider=f"{output.provider}/{output.model}",
            prompt_version=output.prompt_version,
            execution_id=execution.execution_id,
            actor_type=AuditActorType.AGENT,
            parent_ids=parents,
        )

    def stored_design_awaiting_gate(self, workflow_id: uuid.UUID) -> Artefact | None:
        """The latest Design of a workflow that is at ``DESIGN_COMPLETE``, else ``None``.

        ``DESIGN_COMPLETE`` means the Design was generated, validated and stored and only the
        readiness gate is left (a process that died between the two commits of ``run-design``
        leaves exactly this). Nothing may be generated again for it.
        """
        workflow = self._db.get(Workflow, workflow_id)
        if workflow is None or workflow.current_state is not WorkflowState.DESIGN_COMPLETE:
            return None
        designs = [
            a
            for a in self._artefacts.get_for_workflow(workflow_id)
            if a.type == ArtefactType.DESIGN
        ]
        if not designs:
            return None
        return self._artefacts.get_latest_version(designs[0].artefact_id)

    def _investigate(
        self, workflow_id: uuid.UUID, story: Artefact, project: ProjectContext | None
    ) -> InvestigationResult | None:
        """Read the code the story is about before designing it (advisory; None if it cannot)."""
        if self._investigation is None:
            return None
        facts = ""
        grounding = project.data.get("grounding") if project is not None else None
        if grounding:
            facts = render_grounding(grounding, samples=False)
        found = self._investigation.investigate(
            workflow_id,
            story.content,
            request_text=request_text(self._db, workflow_id),
            facts_text=facts,
        )
        if found is None:
            return None
        execution = self._executions.start(
            workflow_id=workflow_id,
            agent_type="investigator",
            model=found.model,
            input_artefact_ids=[story.artefact_id],
            run_metadata={"purpose": "investigation", **found.run_metadata()},
        )
        self._executions.complete(
            execution,
            input_tokens=found.input_tokens,
            output_tokens=found.output_tokens,
            estimated_cost=_cost(found.cost_usd),
        )
        AuditService(self._db).record(
            workflow_id=workflow_id,
            event_type=AuditEventType.TOOL_INVOCATION,
            actor_type=AuditActorType.AGENT,
            actor_id="investigator",
            metadata={
                "event": "investigation_done",
                "report": found.text[:30000],
                **found.run_metadata(),
            },
        )
        return found

    def _require_approved_workflow(
        self, workflow_id: uuid.UUID, *, revising: bool = False
    ) -> Workflow:
        workflow = self._db.get(Workflow, workflow_id)
        if workflow is None:
            raise DesignWorkflowError("Workflow was not found.", workflow_id)
        required = WorkflowState.DESIGN_RUNNING if revising else WorkflowState.APPROVED_FOR_DESIGN
        # A first run that paused on a temporary failure (or was interrupted) is still in
        # DESIGN_RUNNING: running it again picks it up there.
        resuming = not revising and workflow.current_state is WorkflowState.DESIGN_RUNNING
        if workflow.current_state != required and not resuming:
            raise DesignWorkflowError(
                f"Design Agent requires workflow state {required.value}.", workflow_id
            )
        approval = self._db.scalars(
            select(Approval)
            .where(
                Approval.workflow_id == workflow_id,
                Approval.approval_type == ApprovalType.PRODUCT_APPROVAL,
                Approval.decision == ApprovalDecision.APPROVED,
            )
            .order_by(Approval.timestamp.desc())
        ).first()
        if approval is None or not approval.approved_by.strip():
            raise DesignWorkflowError(
                "Design Agent requires a non-empty human product approval.", workflow_id
            )
        return workflow

    def _require_story(self, workflow_id: uuid.UUID, artefact_id: uuid.UUID) -> Artefact:
        try:
            story = self._artefacts.get_latest_version(artefact_id)
        except Exception as exc:
            raise DesignWorkflowError(
                "Source User Story artefact was not found.", workflow_id
            ) from exc
        if story.workflow_id != workflow_id or story.type != ArtefactType.USER_STORY:
            raise DesignWorkflowError(
                "Source artefact must be a User Story belonging to the workflow.", workflow_id
            )
        structural = self._validator.validate(ArtefactType.USER_STORY, story.content)
        if not structural.valid:
            raise DesignWorkflowError("Source User Story failed schema validation.", workflow_id)
        return story

    def _validate_context(self, workflow_id: uuid.UUID, context: DesignContext) -> list[uuid.UUID]:
        valid_ids: list[uuid.UUID] = []
        for artefact_id in context.source_artefact_ids:
            try:
                artefact = self._artefacts.get_latest_version(artefact_id)
            except Exception as exc:
                raise DesignWorkflowError(
                    f"Relevant context artefact '{artefact_id}' was not found.", workflow_id
                ) from exc
            if artefact.workflow_id != workflow_id:
                raise DesignWorkflowError(
                    f"Relevant context artefact '{artefact_id}' belongs to another workflow.",
                    workflow_id,
                )
            valid_ids.append(artefact.artefact_id)
        return valid_ids

    def _begin_attempt(self, attempt: int, max_attempts: int) -> dict[str, Any]:
        """Tell the observer an attempt starts; the keyword arguments that make the agent stream."""
        if self._progress is None:
            return {}
        self._progress.attempt_started("design", attempt, max_attempts, self._config.llm_model)
        return {"on_token": self._progress.token, "on_thinking": self._progress.thinking}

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
            self._progress.attempt_failed("design", attempt, max_attempts, short_reason(reason))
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
                details={"stage": "design_run", "last_valid_state": last_valid_state},
            )

    def _fail(
        self,
        execution: AgentExecution,
        workflow: Workflow,
        reason: str,
        *,
        category: str,
        attempts: int,
        spent: _Spent,
        last_valid_state: str,
        retries_exhausted: bool,
        pause: bool = False,
    ) -> None:
        """Record the failed execution; move the workflow to FAILED unless it ``pause``s (a
        temporary cause: the workflow stays in DESIGN_RUNNING and the stage can run again)."""
        self._executions.fail(
            execution,
            error_message=reason,
            category=category,
            attempts=attempts,
            input_tokens=spent.input_tokens,
            output_tokens=spent.output_tokens,
            estimated_cost=spent.cost,
            details={
                "stage": "design_run",
                "last_valid_state": last_valid_state,
                "retries_exhausted": retries_exhausted,
                "paused": pause,
            },
        )
        if not pause:
            self._transition(workflow, WorkflowState.FAILED)

    def _transition(self, workflow: Workflow, target_state: WorkflowState) -> None:
        machine = WorkflowStateMachine()
        machine.add_listener(make_audit_listener(self._db, actor_type=AuditActorType.SYSTEM))
        try:
            machine.transition(self._db, workflow, target_state)
        except InvalidWorkflowTransitionError as exc:
            raise DesignWorkflowError(str(exc), workflow.workflow_id) from exc


def _format_errors(result: ValidationResult) -> str:
    return "\n".join(f"{error.path} [{error.code}] {error.message}" for error in result.errors)
