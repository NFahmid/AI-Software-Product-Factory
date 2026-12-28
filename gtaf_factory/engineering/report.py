"""Audit collection and the evidence report for a pipeline run.

The evidence JSON is only written after a secret scan finds nothing: a report that
would leak a token is refused, not redacted-and-hoped.
"""

from __future__ import annotations

import json
import platform
import sys
import threading
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtaf_factory.engineering.models import PipelineResult
from gtaf_factory.engineering.secret_scan import SecretHit, scan_object, scan_text
from gtaf_factory.factory_common.audit import AuditEvent

SCHEMA = "smoke-evidence/1"
DEFAULT_REPORT_DIR = Path("reports") / "smoke"


class SecretInReportError(RuntimeError):
    """The evidence report contained something that looks like a credential."""

    def __init__(self, hits: list[SecretHit]) -> None:
        self.hits = hits
        super().__init__(
            "evidence report not written; secret scan hits: " + ", ".join(map(str, hits))
        )


class CollectingAuditSink:
    """Keeps every audit event (already redacted by ``AuditEvent``) for the evidence report."""

    def __init__(self) -> None:
        self.events: list[AuditEvent] = []
        self._lock = threading.Lock()

    def emit(self, event: AuditEvent) -> None:
        with self._lock:
            self.events.append(event)

    def snapshot(self) -> list[AuditEvent]:
        with self._lock:
            return list(self.events)


def audit_rows(
    events: Iterable[AuditEvent], workflow_id: str | None = None
) -> list[dict[str, Any]]:
    return [
        {
            "event_type": e.event_type,
            "actor_id": e.actor_id,
            "workflow_id": e.workflow_id,
            "timestamp": e.timestamp.isoformat(),
            "metadata": e.metadata,
        }
        for e in events
        if workflow_id is None or e.workflow_id == workflow_id
    ]


def build_evidence(
    result: PipelineResult,
    *,
    target_project: str,
    events: Iterable[AuditEvent] = (),
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "generated_at": datetime.now(UTC).isoformat(),
        "target_project": target_project,
        "environment": {
            "platform": platform.platform(),
            "python": sys.version.split()[0],
            **(extra or {}),
        },
        "verdict": result.verdict,
        "result": result.model_dump(mode="json"),
        "audit_events": audit_rows(events, result.workflow_id),
    }


def scan_evidence(evidence: dict[str, Any], known_secrets: Iterable[str]) -> list[SecretHit]:
    known = tuple(known_secrets)
    return scan_object(evidence, known=known) + scan_text(
        json.dumps(evidence, default=str), known=known, where="serialised-json"
    )


def write_evidence(
    evidence: dict[str, Any],
    *,
    known_secrets: Iterable[str],
    directory: Path = DEFAULT_REPORT_DIR,
    now: datetime | None = None,
) -> Path:
    """Write ``evidence-<UTC timestamp>.json``; raise ``SecretInReportError`` instead of
    writing when the secret scan finds anything."""
    hits = scan_evidence(evidence, known_secrets)
    if hits:
        raise SecretInReportError(hits)
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%S%fZ")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"evidence-{stamp}.json"
    path.write_text(
        json.dumps(evidence, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8"
    )
    return path
