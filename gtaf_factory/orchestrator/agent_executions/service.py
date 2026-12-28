"""Application-level agent execution log.

``AgentExecutionService`` is the application-level entry point for
recording a single agent invocation (PM, Design, Engineering, Reviewer,
...) on the ``AgentExecution`` model, satisfying FR-16 (audit logging)
and FR-17 (token/cost tracking). No prior service existed for this model
before the PM Agent needed one; this follows the same
shape as ``ArtefactService``/``AuditService``/``CheckpointService``
(flush-only, caller owns the transaction, one ``AuditService`` call per
lifecycle event) rather than introducing a different pattern.
"""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.database.models.agent_execution import AgentExecution, AgentExecutionStatus
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.factory_common.redaction import scrub
from gtaf_factory.orchestrator.agent_executions.exceptions import (
    AgentExecutionNotFoundError,
    WorkflowNotFoundError,
)
from gtaf_factory.orchestrator.audit.service import AuditService


class AgentExecutionService:
    """Start, complete/fail, and retrieve ``AgentExecution`` rows."""

    def __init__(self, db: Session) -> None:
        self._db = db
        self._audit = AuditService(db)

    def start(
        self,
        workflow_id: uuid.UUID,
        agent_type: str,
        model: str | None = None,
        provider: str | None = None,
        input_artefact_ids: list[uuid.UUID] | None = None,
        run_metadata: dict[str, Any] | None = None,
    ) -> AgentExecution:
        """Record the start of one agent invocation.

        ``run_metadata`` says what kind of run this is (for example ``{"purpose": "revision"}`` or
        ``{"iteration": 2}``), so a cost summary can name each run of an agent that works more
        than once.

        Does not call ``db.commit()`` — the caller owns the transaction
        boundary, consistent with every other persistence service. Records
        an ``AGENT_EXECUTION_STARTED`` audit event in the same flush.
        """
        if self._db.get(Workflow, workflow_id) is None:
            raise WorkflowNotFoundError(workflow_id)

        execution = AgentExecution(
            workflow_id=workflow_id,
            agent_type=agent_type,
            model=model,
            provider=provider,
            input_artefact_ids=[str(a) for a in input_artefact_ids] if input_artefact_ids else None,
            status=AgentExecutionStatus.RUNNING,
            # The real clock, not the transaction's: runs started in one transaction keep their
            # order, and the duration is measured on the same clock as ``completed_at``.
            started_at=datetime.now(UTC),
            run_metadata=dict(run_metadata) if run_metadata else None,
        )
        self._db.add(execution)
        self._db.flush()

        self._audit.record(
            workflow_id=workflow_id,
            event_type=AuditEventType.AGENT_EXECUTION_STARTED,
            actor_type=AuditActorType.AGENT,
            actor_id=agent_type,
            metadata={"execution_id": str(execution.execution_id), "agent_type": agent_type},
        )
        return execution

    def complete(
        self,
        execution: AgentExecution,
        output_artefact_ids: list[uuid.UUID] | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        estimated_cost: Decimal | None = None,
    ) -> AgentExecution:
        """Mark a running execution as ``SUCCEEDED`` and record usage metadata.

        Token/cost fields are left ``None`` when not supplied — this
        service never fabricates a value the caller didn't have (see the
        ``LLMResponse.usage`` contract in ``gtaf_factory.integrations.llm``).
        """
        execution.status = AgentExecutionStatus.SUCCEEDED
        execution.completed_at = datetime.now(UTC)
        execution.output_artefact_ids = (
            [str(a) for a in output_artefact_ids] if output_artefact_ids else None
        )
        execution.input_tokens = input_tokens
        execution.output_tokens = output_tokens
        execution.estimated_cost = estimated_cost
        self._db.add(execution)
        self._db.flush()

        self._audit.record(
            workflow_id=execution.workflow_id,
            event_type=AuditEventType.AGENT_EXECUTION_COMPLETED,
            actor_type=AuditActorType.AGENT,
            actor_id=execution.agent_type,
            metadata={
                "execution_id": str(execution.execution_id),
                "output_artefact_ids": execution.output_artefact_ids,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            },
        )
        return execution

    def fail(
        self,
        execution: AgentExecution,
        error_message: str,
        *,
        category: str | None = None,
        attempts: int | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        estimated_cost: Decimal | None = None,
        details: dict[str, Any] | None = None,
    ) -> AgentExecution:
        """Mark a running execution as ``FAILED`` with an error message.

        Used both for a terminal failure (LLM error, exhausted retries)
        and, by the PM orchestration service, once per failed validation
        attempt via ``record_retry`` below — this method itself always
        represents the execution's final outcome.

        With a ``category`` (a name from the retry policy, for example ``LLM_API_ERROR`` or
        ``SCHEMA_VALIDATION``) it also writes a ``FAILURE`` audit event holding the category, the
        agent, the attempt count and ``details`` (for example the last valid state). Tokens and
        cost already spent by the failed attempts are kept on the execution, never dropped.
        """
        error_message = scrub(error_message)
        execution.status = AgentExecutionStatus.FAILED
        execution.completed_at = datetime.now(UTC)
        execution.error_message = error_message
        if input_tokens is not None:
            execution.input_tokens = input_tokens
        if output_tokens is not None:
            execution.output_tokens = output_tokens
        if estimated_cost is not None:
            execution.estimated_cost = estimated_cost
        self._db.add(execution)
        self._db.flush()

        self._audit.record(
            workflow_id=execution.workflow_id,
            event_type=AuditEventType.AGENT_EXECUTION_FAILED,
            actor_type=AuditActorType.AGENT,
            actor_id=execution.agent_type,
            metadata={"execution_id": str(execution.execution_id), "error": error_message},
        )
        if category is not None:
            self._audit.record(
                workflow_id=execution.workflow_id,
                event_type=AuditEventType.FAILURE,
                actor_type=AuditActorType.AGENT,
                actor_id=execution.agent_type,
                metadata={
                    "event": "agent_failed",
                    "category": category,
                    "agent": execution.agent_type,
                    "attempts": attempts,
                    "execution_id": str(execution.execution_id),
                    "error": error_message,
                    "input_tokens": execution.input_tokens,
                    "output_tokens": execution.output_tokens,
                    **(details or {}),
                },
            )
        return execution

    def record_retry(
        self, execution: AgentExecution, attempt: int, reason: str, details: Any = None
    ) -> None:
        """Record a ``RETRY`` audit event for one failed-then-retried attempt.

        Does not change ``execution.status`` — the execution row remains
        ``RUNNING`` until a terminal ``complete``/``fail`` call; this only
        appends an audit trail entry describing why a retry happened
        (e.g. structural validation errors), per FR-16: every failed attempt preserves useful
        execution/error information.
        """
        execution.retry_count = (execution.retry_count or 0) + 1
        self._db.add(execution)
        self._audit.record(
            workflow_id=execution.workflow_id,
            event_type=AuditEventType.RETRY,
            actor_type=AuditActorType.AGENT,
            actor_id=execution.agent_type,
            metadata={
                "execution_id": str(execution.execution_id),
                "attempt": attempt,
                "reason": reason,
                "details": details,
            },
        )

    def get(self, execution_id: uuid.UUID) -> AgentExecution:
        """Get a single agent execution row by id."""
        execution = self._db.get(AgentExecution, execution_id)
        if execution is None:
            raise AgentExecutionNotFoundError(execution_id)
        return execution
