"""Audit event model and sink protocol shared by every factory component.

The PostgreSQL-backed sink is plugged in later; ``LoggingAuditSink`` writes
structured JSON log lines meanwhile.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator

from gtaf_factory.factory_common.redaction import default_redactor, get_logger

logger = get_logger("factory.audit")


class AuditEvent(BaseModel):
    """Aligned with the project's AuditEvent data model."""

    model_config = ConfigDict(frozen=True)

    workflow_id: str
    event_type: str
    actor_type: str = "system"
    actor_id: str = "gitlab_integration"
    metadata: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("metadata")
    @classmethod
    def _redact_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        # Defence in depth: whatever sink receives the event, it is already redacted.
        redacted: dict[str, Any] = default_redactor.redact_obj(value)
        return redacted


@runtime_checkable
class AuditSink(Protocol):
    def emit(self, event: AuditEvent) -> None: ...


class LoggingAuditSink:
    """Default sink: one structured JSON log line per event."""

    def emit(self, event: AuditEvent) -> None:
        line = json.dumps(
            {
                "workflow_id": event.workflow_id,
                "event_type": event.event_type,
                "actor_type": event.actor_type,
                "actor_id": event.actor_id,
                "metadata": event.metadata,
                "timestamp": event.timestamp.isoformat(),
            },
            default=str,
            sort_keys=True,
        )
        logger.info("%s", line)
