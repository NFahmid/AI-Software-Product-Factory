"""CLI driver for running a single local target workflow + post-run evaluation & diagnosis."""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path
from typing import Any

from gtaf_factory.database.config import settings as app_settings
from gtaf_factory.database.models.artefact import ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType
from gtaf_factory.database.session import SessionLocal
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.self_improve.config import load_self_improve_settings
from gtaf_factory.orchestrator.self_improve.diagnose import diagnose_failed_evaluation
from gtaf_factory.orchestrator.self_improve.evaluate import (
    EvaluationOutcome,
    evaluate_workflow_on_local_repo,
)
from gtaf_factory.orchestrator.self_improve.local_repo_sync import snapshot_working_tree_hashes
from gtaf_factory.orchestrator.self_improve.local_workflow_runner import run_local_repo_workflow
from gtaf_factory.orchestrator.self_improve.publisher import FactoryRepoPublisher


def _record_pipeline_failure_evaluation(
    workflow_id: uuid.UUID,
    *,
    repository_name: str,
    local_repo: Path,
    base_sha: str,
    final_state: str,
    note: str,
) -> EvaluationOutcome:
    with SessionLocal() as db:
        artefacts = ArtefactService(db)
        rows = artefacts.get_for_workflow(workflow_id)
        parent = max(rows, key=lambda a: (a.created_at, a.version)) if rows else None
        summary = (
            f"Workflow stopped in state {final_state} before producing committed code changes "
            f"({note or 'no commit produced'})."
        )
        content: dict[str, Any] = {
            "schema_version": "evaluation-report/1",
            "workflow_id": str(workflow_id),
            "repository": repository_name,
            "local_repo_path": str(local_repo),
            "commit_sha": None,
            "base_sha": base_sha,
            "score": 0,
            "meets_bar": False,
            "summary": summary[:2000],
            "requirements": [],
            "findings": [
                {
                    "summary": f"Pipeline failed at {final_state}",
                    "severity": "critical",
                    "details": summary[:1500],
                    "path": None,
                    "line": None,
                }
            ],
            "unverified_claims_stripped": 0,
            "restored_cleanly": True,
            "source_engineering_run_id": None,
            "source_review_id": None,
            "source_merge_request_id": None,
        }
        art = artefacts.create(
            workflow_id=workflow_id,
            type=ArtefactType.EVALUATION_REPORT,
            content=content,
            produced_by="evaluator",
            status=ArtefactStatus.APPROVED,
            parent_ids=[parent.artefact_id] if parent else None,
            actor_type=AuditActorType.AGENT,
        )
        art_id = art.artefact_id
        db.commit()
        return EvaluationOutcome(
            artefact_id=art_id,
            content=content,
            score=0,
            meets_bar=False,
            summary=summary,
            findings_count=1,
            critical_count=1,
            restored_cleanly=True,
            cost_usd=None,
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-repo", type=Path, required=True)
    parser.add_argument("--project", default="acme/bookreader/bookreader-web")
    parser.add_argument("--base-branch", default="dev")
    parser.add_argument("--statement", required=True)
    parser.add_argument("--output-json", type=Path, default=None)
    args = parser.parse_args()

    local_repo = args.local_repo.resolve()
    pre_run_hashes = snapshot_working_tree_hashes(local_repo)
    print(
        f"[sample] Baseline snapshot of {local_repo}: {len(pre_run_hashes)} files hashed.",
        flush=True,
    )

    wf_res = run_local_repo_workflow(
        local_repo=local_repo,
        problem_statement=args.statement,
        project_path=args.project,
        base_branch=args.base_branch,
        app_config=app_settings,
    )
    print(
        f"[sample] Workflow {wf_res.workflow_id} finished in {wf_res.duration_minutes}m: "
        f"state={wf_res.final_state.value}, branch={wf_res.source_branch}, "
        f"head_sha={wf_res.head_sha}, cost=${wf_res.cost_usd:.4f} ({wf_res.note})",
        flush=True,
    )

    si_cfg = load_self_improve_settings()
    try:
        if wf_res.head_sha and wf_res.head_sha != wf_res.base_sha:
            print(
                "[sample] Copying workflow changes to local repo, running Sonnet Judge, "
                "and restoring original repo...",
                flush=True,
            )
            with SessionLocal() as db:
                eval_out = evaluate_workflow_on_local_repo(
                    db,
                    workflow_id=wf_res.workflow_id,
                    local_repo=local_repo,
                    git_source=wf_res.bare_repo,
                    base_sha=wf_res.base_sha,
                    head_sha=wf_res.head_sha,
                    repository_name=args.project,
                    si_settings=si_cfg,
                    app_config=app_settings,
                )
        else:
            print(
                "[sample] Workflow produced no committed diff; recording failure evaluation...",
                flush=True,
            )
            eval_out = _record_pipeline_failure_evaluation(
                wf_res.workflow_id,
                repository_name=args.project,
                local_repo=local_repo,
                base_sha=wf_res.base_sha,
                final_state=wf_res.final_state.value,
                note=wf_res.note,
            )
    finally:
        wf_res.cleanup_bare()

    post_run_hashes = snapshot_working_tree_hashes(local_repo)
    exact_match = pre_run_hashes == post_run_hashes
    print(
        f"[sample] Evaluation complete: score={eval_out.score}/100, "
        f"meets_bar={eval_out.meets_bar}, findings={eval_out.findings_count}, "
        f"local_repo_exact_match={exact_match}",
        flush=True,
    )
    if not exact_match:
        print("ERROR: Local repository hash mismatch after restore!", file=sys.stderr)
        return 3

    summary_payload: dict[str, Any] = {
        "workflow_id": str(wf_res.workflow_id),
        "final_state": wf_res.final_state.value,
        "workflow_cost_usd": str(wf_res.cost_usd),
        "duration_minutes": wf_res.duration_minutes,
        "note": wf_res.note,
        "evaluation_artefact_id": str(eval_out.artefact_id),
        "score": eval_out.score,
        "meets_bar": eval_out.meets_bar,
        "evaluation_summary": eval_out.summary,
        "requirements": eval_out.content.get("requirements"),
        "findings": eval_out.content.get("findings"),
        "judge_cost_usd": str(eval_out.cost_usd) if eval_out.cost_usd is not None else None,
        "local_repo_restored_byte_exact": exact_match,
    }

    if not eval_out.meets_bar:
        print("[sample] Result below bar — running Sonnet Meta-Diagnostician...", flush=True)
        has_open_mr = bool(FactoryRepoPublisher().list_open_self_improve_mrs())
        with SessionLocal() as db:
            diag = diagnose_failed_evaluation(
                db,
                workflow_id=wf_res.workflow_id,
                repository_name=args.project,
                local_repo_path=str(local_repo),
                fallback_statement=args.statement,
                factory_root=Path.cwd(),
                has_open_factory_mr=has_open_mr,
                si_settings=si_cfg,
                app_config=app_settings,
            )
            prop_id = str(diag.proposal_artefact_id)
            prop_content = dict(diag.proposal_content)
        summary_payload["proposal_artefact_id"] = prop_id
        summary_payload["proposal"] = prop_content
        summary_payload["trigger"] = {
            "should_propose_now": diag.trigger.should_propose_now,
            "reason": diag.trigger.reason,
            "queued_count": diag.trigger.queued_count,
            "category_repeat_count": diag.trigger.category_repeat_count,
        }

    if args.output_json:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(json.dumps(summary_payload, indent=2), encoding="utf-8")

    print("\n=== SAMPLE WORKFLOW SUMMARY JSON ===")
    print(json.dumps(summary_payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
