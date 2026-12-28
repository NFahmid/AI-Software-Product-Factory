"""End-to-end check of the post-workflow evaluation on a real demo copy (dev only; spends money).

1. Hashes the demo copy's files.
2. Either runs one full workflow against a local bare remote seeded from ``--local-repo``
   (``--statement``), or takes an existing workflow (``--workflow``).
3. Queues its evaluation and runs it in the foreground: live run on the demo copy, browser walk,
   judge, diagnosis when below the bar.
4. Checks that an ``evaluation-report/2`` was stored and that the demo copy is byte-for-byte as
   before.

Real model calls (workflow + walk + judge + diagnosis) are made. Nothing is pushed to GitLab and no
factory merge request is opened (approving a proposal stays a separate step in ``/improve``).

    python -m devtools.self_improve_e2e --workflow <uuid>
    python -m devtools.self_improve_e2e --local-repo ~/demo/bookreader-web --statement "..."
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import uuid
from pathlib import Path


def _hashes(root: Path) -> dict[str, str]:
    skip = {".git", "node_modules", ".next", "dist", "build", ".dart_tool", "__pycache__"}
    found: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if any(part in skip for part in rel.parts) or not path.is_file() or path.is_symlink():
            continue
        found[rel.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--workflow", help="evaluate this existing workflow")
    parser.add_argument("--local-repo", type=Path, help="seed a local remote from this clone")
    parser.add_argument("--statement", help="the request for a new workflow (with --local-repo)")
    parser.add_argument("--project", default="acme/bookreader/bookreader-web")
    parser.add_argument("--base-branch", default="dev")
    args = parser.parse_args()

    from gtaf_factory.database.config import settings as app_settings
    from gtaf_factory.database.models.artefact import ArtefactType
    from gtaf_factory.database.models.self_improve_job import SelfImproveJob
    from gtaf_factory.database.session import SessionLocal
    from gtaf_factory.orchestrator.artefacts.service import ArtefactService
    from gtaf_factory.orchestrator.self_improve.dossier import build_dossier
    from gtaf_factory.orchestrator.self_improve.live.demo_config import demo_config_for
    from gtaf_factory.orchestrator.self_improve.worker import (
        JobWorker,
        default_handler,
        enqueue_evaluation,
    )

    extra: dict[str, str] = {}
    if args.workflow:
        workflow_id = uuid.UUID(args.workflow)
        with SessionLocal() as db:
            project = build_dossier(db, workflow_id).project_path or args.project
    else:
        if not (args.local_repo and args.statement):
            parser.error("give --workflow, or --local-repo with --statement")
        from gtaf_factory.orchestrator.self_improve.local_workflow_runner import (
            run_local_repo_workflow,
        )

        print("Running one full workflow against a local remote (real model calls)...", flush=True)
        run = run_local_repo_workflow(
            local_repo=args.local_repo,
            problem_statement=args.statement,
            project_path=args.project,
            base_branch=args.base_branch,
            app_config=app_settings,
        )
        print(f"Workflow {run.workflow_id}: {run.final_state.value}, ${run.cost_usd:.4f}")
        workflow_id, project = run.workflow_id, args.project
        extra["git_remote"] = str(run.bare_repo)

    demo = demo_config_for(project)
    if demo is None:
        print(f"No demo copy configured for {project}: it will be judged from the record only.")
    before = _hashes(Path(demo.path)) if demo is not None and demo.location == "local" else None

    with SessionLocal() as db:
        enqueue_evaluation(db, workflow_id, requested_by="e2e", extra=extra)
        job = db.query(SelfImproveJob).filter_by(workflow_id=workflow_id, status="QUEUED").first()
        if job is None:
            print("An evaluation of this workflow is already running.")
            return 2
        job_id = job.job_id
    worker = JobWorker(SessionLocal, default_handler)
    worker.run_job(job_id, progress=lambda m: print(f"  {m}", flush=True))

    with SessionLocal() as db:
        done = db.get(SelfImproveJob, job_id)
        print(f"Job: {done.status if done else '?'} {(done.error or '') if done else ''}")
        rows = ArtefactService(db).get_for_workflow(workflow_id)
        reports = [r for r in rows if r.type is ArtefactType.EVALUATION_REPORT]
        if not reports:
            print("FAIL: no evaluation report was stored.")
            return 1
        content = max(reports, key=lambda r: (r.created_at, r.version)).content
    print(
        f"Report: {content.get('schema_version')}, score {content.get('score')}, "
        f"live {content.get('live_status')}, {len(content.get('screenshots') or [])} screenshot(s), "
        f"cost ${content.get('cost_usd')}, evidence {content.get('evidence_dir')}"
    )
    ok = content.get("schema_version") == "evaluation-report/2"
    if before is not None and demo is not None:
        after = _hashes(Path(demo.path))
        same = before == after
        print(f"Demo copy unchanged after the run: {'yes' if same else 'NO'}")
        if not same:
            changed = sorted(set(before.items()) ^ set(after.items()))[:10]
            print("  differences:", changed)
        ok = ok and same
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
