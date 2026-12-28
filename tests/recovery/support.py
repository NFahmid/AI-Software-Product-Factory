"""Helpers for the recovery tests: run a delivery in a process that dies, and read what it left."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

from gtaf_factory.database.models import AgentExecution, Artefact, AuditEvent, Checkpoint, Workflow

ROOT = Path(__file__).resolve().parents[2]
KILLED = 137


@dataclass(frozen=True)
class KilledRun:
    returncode: int
    workflow_id: uuid.UUID
    bare: Path
    root: Path
    stdout: str


def run_killable(url: URL, root: Path, kill_at: str, *, start: str = "engineering") -> KilledRun:
    """Run ``tests/recovery/killable.py`` against the database ``url``; it dies at ``kill_at``."""
    env = {
        **os.environ,
        "DATABASE_URL": url.render_as_string(hide_password=False),
        "PYTHONPATH": str(ROOT),
    }
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "tests.recovery.killable",
            json.dumps({"root": str(root), "kill_at": kill_at, "start": start}),
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
    assert lines, f"the run printed no identifiers:\n{done.stdout}\n{done.stderr[-2000:]}"
    info = json.loads(lines[0])
    return KilledRun(
        done.returncode, uuid.UUID(info["workflow_id"]), Path(info["bare"]), root, done.stdout
    )


# ----- reading what is in the database -----


def artefact_hashes(db: Session, workflow_id: uuid.UUID) -> dict[tuple[str, int], str]:
    """(artefact id, version) -> content hash of every stored artefact version."""
    db.expire_all()
    rows = db.scalars(select(Artefact).where(Artefact.workflow_id == workflow_id))
    return {(str(a.artefact_id), a.version): str(a.content_hash) for a in rows}


def executions(db: Session, workflow_id: uuid.UUID) -> list[AgentExecution]:
    db.expire_all()
    return list(
        db.scalars(
            select(AgentExecution)
            .where(AgentExecution.workflow_id == workflow_id)
            .order_by(AgentExecution.started_at)
        )
    )


def audit_events(db: Session, workflow_id: uuid.UUID) -> list[AuditEvent]:
    db.expire_all()
    return list(
        db.scalars(
            select(AuditEvent)
            .where(AuditEvent.workflow_id == workflow_id)
            .order_by(AuditEvent.sequence)
        )
    )


def checkpoints(db: Session, workflow_id: uuid.UUID) -> list[Checkpoint]:
    db.expire_all()
    return list(
        db.scalars(
            select(Checkpoint)
            .where(Checkpoint.workflow_id == workflow_id)
            .order_by(Checkpoint.created_at)
        )
    )


def state_of(db: Session, workflow_id: uuid.UUID) -> str:
    db.expire_all()
    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None
    return str(workflow.current_state)


def describe(db: Session, workflow_id: uuid.UUID) -> dict[str, Any]:
    """A compact picture of the workflow, for the 'what did the kill leave' probes."""
    return {
        "state": state_of(db, workflow_id),
        "artefacts": sorted((str(a.type), a.version) for a in _artefacts(db, workflow_id)),
        "executions": [
            (e.agent_type, str(e.status), e.retry_count) for e in executions(db, workflow_id)
        ],
        "checkpoints": [(str(c.state), str(c.status)) for c in checkpoints(db, workflow_id)],
    }


def _artefacts(db: Session, workflow_id: uuid.UUID) -> list[Artefact]:
    db.expire_all()
    return list(db.scalars(select(Artefact).where(Artefact.workflow_id == workflow_id)))
