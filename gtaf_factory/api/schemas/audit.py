"""Pydantic response schema for the workflow audit-history endpoint."""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel


class AuditEventResponse(BaseModel):
    """One ``AuditEvent`` row, as returned by ``GET /workflows/{workflow_id}/audit``."""

    event_id: uuid.UUID
    workflow_id: uuid.UUID
    event_type: str
    actor_type: str
    actor_id: str | None
    metadata: dict[str, Any] | None
    timestamp: datetime


class AuditHistoryResponse(BaseModel):
    """Full chronological audit trail for a workflow."""

    workflow_id: uuid.UUID
    events: list[AuditEventResponse]
