"""Everything the review viewer shows about a workflow, read from what is already stored.

The viewer creates nothing: the story, each engineering iteration, its CI result and review, the
Draft MR, and the local copy and version (phase 1) are read from the artefact store and the local
copy tables. Every string leaves through the redactor (NFR-LC-8), and the fingerprint
(``fingerprint``) changes exactly when something shown here changes, so a page can poll cheaply.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models import (
    LocalCopy,
    LocalCopyVersion,
    Workflow,
)
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.factory_common.redaction import scrub_obj
from gtaf_factory.factory_common.review_viewer.backend import NotFound
from gtaf_factory.orchestrator.artefacts.service import ArtefactService

MAX_OUTPUT_CHARS = 4000
MAX_OUTPUT_LINES = 40
PANEL_NOT_AVAILABLE = "Not available in this version."
PANEL_APP_OFF = (
    "The running app is not running for this workflow. It needs LOCAL_PREVIEW_APP_ENABLED=true, "
    "a preview: section in the project's validation config and an interactive session or --run-app."
)


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _latest_by_iteration(
    service: ArtefactService, refs: list[Any], kind: ArtefactType
) -> dict[int, dict[str, Any]]:
    """The newest artefact of ``kind`` of each iteration, by when it was written: two lineages of
    one iteration (a resumed run continues the record of the interrupted one) can both be at the
    same version."""
    best: dict[int, tuple[Any, dict[str, Any]]] = {}
    for ref in refs:
        if ref.type is not kind:
            continue
        latest = service.get_latest_version(ref.artefact_id)
        iteration = _int(latest.content.get("iteration")) or 0
        if iteration not in best or latest.created_at > best[iteration][0]:
            best[iteration] = (latest.created_at, latest.content)
    return {i: content for i, (_, content) in best.items()}


def _single(service: ArtefactService, refs: list[Any], kind: ArtefactType) -> dict[str, Any]:
    for ref in refs:
        if ref.type is kind:
            content = service.get_latest_version(ref.artefact_id).content
            return content if isinstance(content, dict) else {}
    return {}


def _tail(text: str) -> str:
    lines = text.splitlines()[-MAX_OUTPUT_LINES:]
    return "\n".join(lines)[-MAX_OUTPUT_CHARS:]


def _ci(content: dict[str, Any]) -> dict[str, Any]:
    checks = []
    for check in content.get("checks") or []:
        output = ""
        if check.get("status") not in ("passed", "skipped"):
            parts = [
                str((check.get(stream) or {}).get("text") or "") for stream in ("stdout", "stderr")
            ]
            output = _tail("\n".join(p for p in parts if p.strip()))
        checks.append(
            {
                "name": check.get("name"),
                "status": check.get("status"),
                "required": bool(check.get("required")),
                "exit_code": check.get("exit_code"),
                "duration_seconds": check.get("duration_seconds"),
                "failure_reason": check.get("failure_reason"),
                "output_tail": output,
            }
        )
    return {
        "status": content.get("status"),
        "counts": content.get("counts") or {},
        "checks": checks,
    }


def _review(content: dict[str, Any]) -> dict[str, Any]:
    keep = (
        "review_id",
        "decision",
        "summary",
        "criteria_results",
        "blocking_issues",
        "non_blocking_issues",
        "test_gaps",
        "security_concerns",
        "independence",
    )
    return {key: content.get(key) for key in keep}


def _iteration(
    number: int,
    run: dict[str, Any],
    ci: dict[str, Any] | None,
    review: dict[str, Any] | None,
) -> dict[str, Any]:
    files = [f for f in run.get("diff_files") or [] if isinstance(f, dict)]
    return {
        "iteration": number,
        "run_id": run.get("run_id"),
        "status": run.get("status"),
        "branch": run.get("branch"),
        "commit_sha": run.get("commit_sha"),
        "pushed": bool(run.get("pushed")),
        "base_sha": run.get("base_sha_before"),
        "files": len(files),
        "additions": sum(_int(f.get("additions")) or 0 for f in files),
        "deletions": sum(_int(f.get("deletions")) or 0 for f in files),
        "error": (
            {
                "phase": run.get("failed_phase"),
                "category": run.get("error_category"),
                "message": run.get("error_message"),
            }
            if run.get("status") != "SUCCEEDED"
            else None
        ),
        "ci": _ci(ci) if ci else None,
        "review": _review(review) if review else None,
    }


def _local_copy(db: Session, workflow_id: uuid.UUID, host: str) -> tuple[Any, Any]:
    version = db.scalars(
        select(LocalCopyVersion).where(LocalCopyVersion.workflow_id == workflow_id)
    ).first()
    copy = db.get(LocalCopy, version.copy_id) if version is not None else None
    if copy is not None and copy.host != host:
        copy = None
    return copy, version


def workflow_summary(db: Session, workflow_id: uuid.UUID, host: str) -> dict[str, Any]:
    """The JSON-ready summary of one workflow. Raises ``NotFound`` for an unknown id."""
    workflow = db.get(Workflow, workflow_id)
    if workflow is None:
        raise NotFound("no such workflow")
    service = ArtefactService(db)
    refs = service.get_for_workflow(workflow_id)
    runs = _latest_by_iteration(service, refs, ArtefactType.ENGINEERING_RUN)
    cis = _latest_by_iteration(service, refs, ArtefactType.CI_RESULT)
    reviews = _latest_by_iteration(service, refs, ArtefactType.REVIEW_REPORT)
    story = _single(service, refs, ArtefactType.USER_STORY)
    mr = _single(service, refs, ArtefactType.MERGE_REQUEST)
    copy, version = _local_copy(db, workflow_id, host)

    # An engineering run with no iteration number (an old run) is shown as iteration 1.
    iterations = [
        _iteration(n or 1, run, cis.get(n), reviews.get(n)) for n, run in sorted(runs.items())
    ]
    shots_by_iteration = {
        int(i.get("iteration", 0)): i.get("shots")
        for i in (version.iterations if version is not None else None) or []
        if isinstance(i.get("shots"), dict)
    }
    for item in iterations:
        item["shots"] = shots_by_iteration.get(item["iteration"])
    summary: dict[str, Any] = {
        "workflow": {
            "id": str(workflow.workflow_id),
            "name": workflow.name,
            "state": workflow.current_state.value,
            "status": str(
                workflow.status.value if hasattr(workflow.status, "value") else workflow.status
            ),
            "created_at": workflow.created_at.isoformat(),
            "updated_at": workflow.updated_at.isoformat(),
        },
        "story": {
            "id": story.get("story_id"),
            "title": story.get("title"),
            "as_a": story.get("as_a"),
            "i_want": story.get("i_want"),
            "so_that": story.get("so_that"),
            "criteria": [str(c) for c in story.get("acceptance_criteria") or []],
        },
        "iterations": iterations,
        "mr": (
            {
                "url": mr.get("mr_url"),
                "iid": mr.get("mr_iid"),
                "title": mr.get("title"),
                "source_branch": mr.get("source_branch"),
                "target_branch": mr.get("target_branch"),
            }
            if mr
            else None
        ),
        "local_copy": (
            {"folder": copy.folder, "status": copy.status.value, "base_sha": copy.base_commit_sha}
            if copy is not None
            else None
        ),
        "version": (
            {
                "id": str(version.version_id),
                "status": version.status.value,
                "baseline_sha": version.baseline_sha,
                "final_sha": version.final_sha,
                "decided_by": version.decided_by,
            }
            if version is not None
            else None
        ),
        "panels": {"screenshots": PANEL_NOT_AVAILABLE, "app": PANEL_APP_OFF},
    }
    cleaned: dict[str, Any] = scrub_obj(summary)
    cleaned["etag"] = fingerprint(db, workflow_id)
    return cleaned


def fingerprint(db: Session, workflow_id: uuid.UUID) -> str:
    """Equal for two calls when nothing the summary shows has changed in between."""
    workflow = db.get(Workflow, workflow_id)
    if workflow is None:
        raise NotFound("no such workflow")
    service = ArtefactService(db)
    parts = [workflow.current_state.value, workflow.updated_at.isoformat()]
    for ref in sorted(service.get_for_workflow(workflow_id), key=lambda r: str(r.artefact_id)):
        latest = service.get_latest_version(ref.artefact_id)
        parts.append(f"{ref.artefact_id}:{latest.version}")
    version = db.scalars(
        select(LocalCopyVersion).where(LocalCopyVersion.workflow_id == workflow_id)
    ).first()
    if version is not None:
        parts += [
            version.status.value,
            str(len(version.iterations or [])),
            str(version.final_sha),
            str(version.baseline_sha),
        ]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:24]
