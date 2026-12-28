"""The artefacts an engineering run leaves behind, for success and failure alike.

``ENGINEERING_RUN`` (parents: story, design, context manifest) says what happened: status, failed
phase and category, the classified failure, every retry attempt, the escalation marker, the
state a resume restarts from, tokens and cost of *all* attempts, tests, policy checks, branch and
commit. ``CODE_EXECUTION_RESULT`` (child of the run) holds the redacted logs and the preserved
patch. A resumed run is stored as a new *version* of the failed run's artefact, so the history of
one iteration is one lineage.

Everything is redacted with every known credential value and scanned for secrets before it is
stored; a hit drops the bulky text instead of storing it.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType
from gtaf_factory.engineering.secret_scan import scan_object
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.engineer.iteration_links import previous_iteration_links
from gtaf_factory.orchestrator.engineer.run_context import (
    ACTOR_ID,
    OMITTED,
    RUN_ARTEFACT_SCHEMA,
    RunContext,
)


def cap(text: str, limit: int) -> str:
    return text if len(text) <= limit else "[truncated]\n" + text[-limit:]


def run_content(ctx: RunContext, status: str) -> dict[str, Any]:
    r = ctx.result
    info = ctx.info
    failure = ctx.failure
    harness: dict[str, Any] = {}
    if ctx.coding is not None:
        c = ctx.coding
        harness = {
            "name": c.harness_name,
            "status": c.status.value,
            "failure_category": c.failure_category.value if c.failure_category else None,
            "failure_reason": c.failure_reason,
            "exit_code": c.exit_code,
            "duration_seconds": round(c.duration_seconds, 3),
            "started_at": c.started_at.isoformat(),
            "ended_at": c.ended_at.isoformat(),
            "model": c.model,
            "provider": c.provider,
            "input_tokens": c.input_tokens,
            "output_tokens": c.output_tokens,
            "estimated_cost_usd": c.estimated_cost_usd,
            "changed_files": list(c.changed_files),
            "runtime": json.loads(json.dumps(c.raw_metadata, default=str)),
        }
    content: dict[str, Any] = {
        "schema": RUN_ARTEFACT_SCHEMA,
        "run_id": ctx.run_id,
        "iteration": ctx.iteration,
        "status": status,
        "failed_phase": failure.phase if failure else None,
        "error_category": failure.category if failure else None,
        "error_rule_id": failure.rule_id if failure else None,
        "error_message": str(failure) if failure else None,
        "error_details": failure.details if failure else {},
        "error_traceback": ctx.traceback_text or None,
        "failure": info.summary() if info is not None and failure is not None else None,
        "retries": {
            "total": ctx.retry_log.retries,
            "attempts": [a.as_dict() for a in ctx.retry_log.attempts],
            "budget_limit": ctx.budget.limit,
            "budget_used": ctx.budget.used,
        },
        "escalation": {
            "needs_human_intervention": ctx.needs_human,
            "recommended_action": ctx.recommended_action.value if ctx.recommended_action else None,
        },
        "last_valid_state": ctx.last_valid_state or r.initial_state,
        "spent": {
            "input_tokens": ctx.spent_input_tokens if ctx.spent_any else None,
            "output_tokens": ctx.spent_output_tokens if ctx.spent_any else None,
            "estimated_cost_usd": float(ctx.spent_cost_usd) if ctx.spent_cost_reported else None,
        },
        "resume": {
            "number": ctx.resume_number,
            "previous_run_artefact_id": (
                str(ctx.previous_run.artefact_id) if ctx.previous_run is not None else None
            ),
        },
        "repository": {
            "name": ctx.deps.repository.name,
            "base_branch": ctx.base_branch,
            "test_command": list(ctx.deps.repository.test_command),
            "test_steps": [s.shown for s in ctx.deps.repository.test_steps],
        },
        "story_id": ctx.story_id,
        "branch": ctx.branch,
        "commit_sha": r.commit_sha,
        "pushed": r.pushed,
        "remote_branch_sha": r.remote_branch_sha,
        "base_sha_before": r.base_sha_before,
        "base_sha_after": r.base_sha_after,
        "changed_files": r.changed_files,
        "diff_files": [f.model_dump() for f in r.diff_files],
        "patch_preserved": r.patch_preserved,
        "harness": harness,
        "baseline_tests": r.baseline.model_dump() if r.baseline else None,
        "post_run_tests": r.post_run_tests.model_dump() if r.post_run_tests else None,
        "policy_checks": [p.model_dump() for p in r.policy_checks],
        "risky_changes": list(r.risky_changes),
        "traceability": {
            "story_artefact_id": r.story_artefact_id,
            "design_artefact_id": r.design_artefact_id,
            "context_manifest_id": r.context_manifest_id,
            "agent_execution_id": r.agent_execution_id,
        },
        "cleanup": r.cleanup,
        "handler_errors": list(ctx.handler_errors),
    }
    return ctx.clean_obj(content)  # type: ignore[no-any-return]


def logs_content(ctx: RunContext) -> dict[str, Any]:
    content: dict[str, Any] = {
        "schema": "engineering-run-logs/1",
        "run_id": ctx.run_id,
        "logs": dict(ctx.logs),
        "patch": ctx.patch,
        "patch_truncated": ctx.patch_truncated,
        "committed_patch": ctx.committed_patch,
        "committed_patch_truncated": ctx.committed_patch_truncated,
        # The commit the patch applies to (a correction's base is the iteration before it).
        "patch_base": ctx.head_before or None,
    }
    return ctx.clean_obj(content)  # type: ignore[no-any-return]


def safe_content(
    ctx: RunContext, content: dict[str, Any], *, drop: tuple[str, ...]
) -> dict[str, Any]:
    """Never store a secret: scan, drop the bulky text on a hit, scan again."""
    secrets = ctx.deps.known_secrets
    if not scan_object(content, known=secrets):
        return content
    for key in drop:
        if key in content:
            content[key] = OMITTED if isinstance(content[key], str) else {}
    if "logs" in content:
        content["logs"] = {name: OMITTED for name in content["logs"]}
    if "failure" in content and isinstance(content["failure"], dict):
        content["failure"]["diagnostics"] = {"omitted": "secret scan hit"}
    content["secret_scan_hit"] = True
    if scan_object(content, known=secrets):
        raise RuntimeError("a secret was found in the run record and could not be removed")
    return content


def write_run_artefacts(ctx: RunContext, status: str) -> tuple[Artefact, Artefact]:
    """Create (or, when resuming, add a version to) the run artefact, plus the logs artefact."""
    assert ctx.story is not None and ctx.design is not None
    artefacts = ArtefactService(ctx.deps.db)
    parents = [ctx.story.artefact_id, ctx.design.artefact_id]
    manifest_id = (
        uuid.UUID(ctx.result.context_manifest_id) if ctx.result.context_manifest_id else None
    )
    if manifest_id is not None:
        parents.append(manifest_id)
    # A correction is linked to the review that asked for it (and the review's own parents
    # link it on to the CI result and the earlier run): story -> design -> run -> CI -> review
    # -> correction run.
    review_ref = ctx.assembled.manifest.review if ctx.assembled else None
    review_id = uuid.UUID(review_ref.artefact_id) if review_ref is not None else None
    if review_id is not None:
        parents.append(review_id)
    # A correction is also linked to the iteration before it (its run, and for a CI-triggered one
    # its CI result), and the versions of the lineages it links to are pinned (see
    # ``gtaf_factory.orchestrator.engineer.iteration_links``).
    links = previous_iteration_links(
        artefacts, ctx.workflow_id, ctx.iteration, has_review=review_id is not None
    )
    for parent in links.parents:
        if parent not in parents:
            parents.append(parent)
    pins = dict(links.pins)
    if review_ref is not None:
        pins[review_ref.artefact_id] = review_ref.version
    template = ctx.assembled.manifest.template_version if ctx.assembled else None
    body = run_content(ctx, status)
    if pins:
        body.setdefault("traceability", {})["parent_versions"] = pins
    content = safe_content(ctx, body, drop=("harness", "failure", "error_traceback"))
    execution_id = ctx.execution.execution_id if ctx.execution else None
    if ctx.previous_run is not None:
        run_artefact = artefacts.create_version(
            ctx.previous_run.artefact_id,
            content,
            produced_by=ACTOR_ID,
            status=ArtefactStatus.DRAFT,
            model_provider=ctx.deps.model,
            prompt_version=template,
            execution_id=execution_id,
            actor_type=AuditActorType.SYSTEM,
        )
        if manifest_id is not None and str(manifest_id) not in (run_artefact.parent_ids or []):
            manifest = artefacts.get_latest_version(manifest_id)
            artefacts.link_parent(run_artefact, manifest)
        if review_id is not None and str(review_id) not in (run_artefact.parent_ids or []):
            artefacts.link_parent(run_artefact, artefacts.get_latest_version(review_id))
    else:
        run_artefact = artefacts.create(
            ctx.workflow_id,
            ArtefactType.ENGINEERING_RUN,
            content,
            produced_by=ACTOR_ID,
            status=ArtefactStatus.DRAFT,
            parent_ids=parents,
            model_provider=ctx.deps.model,
            prompt_version=template,
            execution_id=execution_id,
            actor_type=AuditActorType.SYSTEM,
        )
    logs_artefact = artefacts.create(
        ctx.workflow_id,
        ArtefactType.CODE_EXECUTION_RESULT,
        safe_content(ctx, logs_content(ctx), drop=("patch", "committed_patch")),
        produced_by=ACTOR_ID,
        status=ArtefactStatus.DRAFT,
        parent_ids=[run_artefact.artefact_id],
        execution_id=execution_id,
        actor_type=AuditActorType.SYSTEM,
    )
    ctx.result.engineering_run_artefact_id = str(run_artefact.artefact_id)
    ctx.result.logs_artefact_id = str(logs_artefact.artefact_id)
    return run_artefact, logs_artefact
