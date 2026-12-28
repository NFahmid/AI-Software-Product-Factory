"""Reading an agent's output (and what it cost) back out of the database, and fingerprinting code.

Used after the full run (to save version 1 of every agent) and after each single-agent re-run
(before its transaction is rolled back, while its rows still exist).
"""

from __future__ import annotations

import hashlib
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.database.models.agent_execution import AgentExecution
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.orchestrator.artefacts.service import ArtefactService

REPO_ROOT = Path(__file__).resolve().parents[2]
#: The product source whose changes can change an agent's output.
SOURCE_DIRS = tuple(
    f"gtaf_factory/{name}"
    for name in ("agents", "prompts", "orchestrator", "schemas", "policies", "factory_common")
)


@dataclass(frozen=True)
class Captured:
    """One agent's output as the database holds it right now."""

    content: dict[str, Any]
    meta: dict[str, Any] = field(default_factory=dict)


def code_fingerprint(prompt_version: str | None = None, root: Path = REPO_ROOT) -> dict[str, Any]:
    """Which source produced an output: a hash of the product source, plus the git commit.

    The hash covers the working tree (uncommitted edits included), so two runs with a prompt edit
    in between have different fingerprints even though no commit was made.
    """
    digest = hashlib.sha256()
    files = 0
    for name in SOURCE_DIRS:
        for path in sorted((root / name).rglob("*")):
            if path.suffix not in {".py", ".yaml", ".json"} or "__pycache__" in path.parts:
                continue
            digest.update(path.relative_to(root).as_posix().encode())
            digest.update(path.read_bytes())
            files += 1
    head = ""
    try:
        head = subprocess.run(  # noqa: S603 - fixed arguments
            ["git", "rev-parse", "--short", "HEAD"],  # noqa: S607
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return {
        "source_sha": digest.hexdigest()[:12],
        "files": files,
        "git_head": head,
        "prompt_version": prompt_version or "",
    }


def newest(db: Session, workflow_id: uuid.UUID, kind: ArtefactType) -> Artefact | None:
    """The most recently written row of ``kind`` (the latest version of the newest lineage)."""
    rows = [a for a in ArtefactService(db).get_for_workflow(workflow_id) if a.type == kind]
    # Rows written in one transaction share a timestamp, so the version breaks the tie.
    return max(rows, key=lambda a: (a.created_at, a.version)) if rows else None


def execution_meta(db: Session, artefact: Artefact | None) -> dict[str, Any]:
    """Model, prompt, tokens, cost and time of the run that wrote ``artefact``."""
    if artefact is None:
        return {}
    meta: dict[str, Any] = {
        "artefact_id": str(artefact.artefact_id),
        "artefact_version": artefact.version,
        "prompt_version": artefact.prompt_version or "",
        "model": artefact.model_provider or "",
    }
    execution = (
        db.get(AgentExecution, artefact.execution_id) if artefact.execution_id is not None else None
    )
    if execution is not None:
        duration = (
            (execution.completed_at - execution.started_at).total_seconds()
            if execution.completed_at
            else None
        )
        meta.update(
            {
                "model": f"{execution.provider}/{execution.model}"
                if execution.provider
                else (execution.model or meta["model"]),
                "input_tokens": execution.input_tokens,
                "output_tokens": execution.output_tokens,
                "cost_usd": None
                if execution.estimated_cost is None
                else float(execution.estimated_cost),
                "retries": execution.retry_count or 0,
                "duration_seconds": duration,
            }
        )
    return meta


def capture_pm(db: Session, workflow_id: uuid.UUID) -> Captured | None:
    opportunity = newest(db, workflow_id, ArtefactType.PRODUCT_OPPORTUNITY)
    story = newest(db, workflow_id, ArtefactType.USER_STORY)
    if opportunity is None or story is None:
        return None
    return Captured(
        {"opportunity": opportunity.content, "user_story": story.content},
        execution_meta(db, story),
    )


def capture_design(db: Session, workflow_id: uuid.UUID) -> Captured | None:
    design = newest(db, workflow_id, ArtefactType.DESIGN)
    return None if design is None else Captured(design.content, execution_meta(db, design))


def capture_engineering(db: Session, workflow_id: uuid.UUID) -> Captured | None:
    run = newest(db, workflow_id, ArtefactType.ENGINEERING_RUN)
    ci = newest(db, workflow_id, ArtefactType.CI_RESULT)
    if run is None or ci is None:
        return None
    return Captured(
        {"engineering_run": run.content, "ci_result": ci.content}, execution_meta(db, run)
    )


def capture_review(db: Session, workflow_id: uuid.UUID) -> Captured | None:
    review = newest(db, workflow_id, ArtefactType.REVIEW_REPORT)
    return None if review is None else Captured(review.content, execution_meta(db, review))


CAPTURE = {
    "pm": capture_pm,
    "design": capture_design,
    "engineering": capture_engineering,
    "review": capture_review,
}


def lineages(db: Session, workflow_id: uuid.UUID) -> dict[str, str]:
    """The artefact lineage ids of the demo workflow (so a re-run can be laid over them)."""
    out: dict[str, str] = {}
    for name, kind in (
        ("opportunity", ArtefactType.PRODUCT_OPPORTUNITY),
        ("user_story", ArtefactType.USER_STORY),
        ("design", ArtefactType.DESIGN),
    ):
        row = newest(db, workflow_id, kind)
        if row is not None:
            out[name] = str(row.artefact_id)
    return out
