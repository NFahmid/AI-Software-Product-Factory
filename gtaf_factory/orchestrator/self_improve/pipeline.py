"""One post-workflow evaluation job, end to end (the worker's handler).

1. Build the dossier (the whole workflow).
2. If the workflow reached a merge request and its repository has a web demo copy configured:
   open a live session on the copy (apply the change, build, start), read the final code from the
   copy's git, walk the running app in a browser, then stop and restore the copy.
   Otherwise (failed/escalated workflow, mobile app, no demo copy): judge from the stored record.
3. Judge the whole workflow (``evaluation-report/2``).
4. Below the bar: diagnose the blamed stage and queue a finding; the proposal waits for a person
   in ``/improve`` (nothing is ever changed in the factory without approval).
"""

from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

from gtaf_factory.database.config import settings as app_settings
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.orchestrator.self_improve.budget import BudgetExceeded, CostBudget
from gtaf_factory.orchestrator.self_improve.config import (
    SelfImproveSettings,
    load_self_improve_settings,
)
from gtaf_factory.orchestrator.self_improve.dossier import WorkflowDossier, build_dossier
from gtaf_factory.orchestrator.self_improve.judge import (
    CodeView,
    LiveView,
    code_view_from_dossier,
    code_view_from_git,
    evaluate_workflow,
)
from gtaf_factory.orchestrator.self_improve.live.demo_config import DemoConfig, demo_config_for
from gtaf_factory.orchestrator.self_improve.live.demo_copy import DemoCopyError
from gtaf_factory.orchestrator.self_improve.live.runtime import GitReader, LocalRuntime
from gtaf_factory.orchestrator.self_improve.live.service import LiveSession, live_session
from gtaf_factory.orchestrator.self_improve.worker import JobContext, SkipJob

logger = get_logger("factory.self_improve")

SKIP_STATES = frozenset({"CANCELLED"})


def evidence_dir_for(cfg: SelfImproveSettings, workflow_id: uuid.UUID) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = cfg.data_dir / "evidence" / str(workflow_id) / stamp
    path.mkdir(parents=True, exist_ok=True)
    return path


def _image_uri(path: Path) -> str:
    return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def _live_view(
    session: LiveSession,
    walk: object | None,
    evidence_dir: Path,
    max_images: int,
) -> LiveView:
    texts = [session.summary_text()]
    refs = set(session.refs)
    images: list[str] = []
    shots: list[str] = []
    status = session.status
    if walk is not None:
        from gtaf_factory.orchestrator.self_improve.live.walk.service import WalkEvidence

        assert isinstance(walk, WalkEvidence)
        texts.append(walk.text)
        refs |= walk.refs
        for shot in walk.screenshots:
            shots.append(shot.name)
            if len(images) < max_images:
                images.append(_image_uri(shot))
        if walk.error and status == "run_live" and not walk.steps_run:
            status = "walk_failed"
    if session.restore_notes:
        texts.append("Demo copy notes: " + "; ".join(session.restore_notes))
    text = "\n\n".join(t for t in texts if t)
    (evidence_dir / "live.txt").write_text(text, encoding="utf-8")
    return LiveView(
        status=status,
        text=text,
        refs=frozenset(refs),
        images=tuple(images),
        screenshots=tuple(shots),
        evidence_dir=str(evidence_dir),
        local_repo_path=(
            session.config.path
            if session.config.location == "local"
            else f"{session.config.host}:{session.config.path}"
        ),
        restored_cleanly=session.restored_cleanly,
    )


def _workflow_refs(repo: Path, workflow_id: uuid.UUID) -> list[str]:
    """The workflow's refs in a local copy, most useful first: ``final``, then ``iter-N`` newest
    first, then ``base``. ``final`` is only written once a person saves the version, so a workflow
    that has just opened its Draft MR (when the evaluation runs) usually has only ``iter-N``."""
    prefix = f"refs/factory/{workflow_id}/"
    result = LocalRuntime().run(
        ["git", "-C", str(repo), "for-each-ref", "--format=%(refname)", prefix], timeout=30
    )
    names = (
        [line.strip() for line in result.stdout.splitlines() if line.strip()] if result.ok else []
    )

    def rank(ref: str) -> tuple[int, int]:
        name = ref.removeprefix(prefix)
        if name == "final":
            return (0, 0)
        if name.startswith("iter-") and name[5:].isdigit():
            return (1, -int(name[5:]))
        return (2, 0)

    return sorted((n for n in names if n.startswith(prefix)), key=rank) or [f"{prefix}final"]


def _factory_copy_repos(dossier: WorkflowDossier) -> list[Path]:
    """The factory's own local copies of the workflow's repository (on this machine)."""
    try:
        from sqlalchemy import select

        from gtaf_factory.database.models.local_copy import LocalCopy
        from gtaf_factory.database.session import SessionLocal
        from gtaf_factory.orchestrator.local_copies.config import resolve_local_copy_root

        with SessionLocal() as db:
            rows = db.scalars(
                select(LocalCopy).where(
                    LocalCopy.project_path == dossier.project_path,
                    LocalCopy.deleted_at.is_(None),
                )
            ).all()
        root = resolve_local_copy_root(app_settings.local_copy_root)
    except Exception:  # noqa: BLE001 - only a fallback
        return []
    return [repo for row in rows if (repo := root / row.folder / "repo").is_dir()]


def factory_copy_sources(dossier: WorkflowDossier) -> list[tuple[str, str]]:
    """The factory's own local copy of the repository as a fetch source (local demo copies).

    Local copies keep every workflow's commits under ``refs/factory/<workflow>/...``, so a demo
    copy on this machine can fetch the change without a GitLab login.
    """
    sources: list[tuple[str, str]] = []
    for repo in _factory_copy_repos(dossier):
        try:
            refs = _workflow_refs(repo, dossier.workflow_id)
        except Exception:  # noqa: BLE001 - only a fallback
            refs = [f"refs/factory/{dossier.workflow_id}/final"]
        sources.extend((str(repo), ref) for ref in refs)
    return sources


def code_view_from_factory_copy(dossier: WorkflowDossier) -> CodeView | None:
    """The final diff and head files read from the factory's local copy, when it holds both
    commits. Used when the app is not run live: successful engineering runs store no patch, so
    without this the judge would see no code at all."""
    if not (dossier.base_sha and dossier.head_sha):
        return None
    for repo in _factory_copy_repos(dossier):
        try:
            reader = GitReader(LocalRuntime(), str(repo))
            if reader.has_commit(dossier.base_sha) and reader.has_commit(dossier.head_sha):
                return code_view_from_git(
                    reader, dossier.base_sha, dossier.head_sha, dossier.raw_statement
                )
        except Exception as exc:  # noqa: BLE001 - only a fallback
            logger.warning("Could not read the change from the local copy: %s", exc)
    return None


def _judge_live(
    ctx: JobContext,
    dossier: WorkflowDossier,
    demo: DemoConfig,
    cfg: SelfImproveSettings,
    budget: CostBudget,
) -> tuple[CodeView, LiveView]:
    assert dossier.base_sha and dossier.head_sha
    evidence = evidence_dir_for(cfg, dossier.workflow_id)
    with live_session(
        demo,
        base_sha=dossier.base_sha,
        head_sha=dossier.head_sha,
        branch=dossier.branch,
        local_state_root=cfg.data_dir / "demo-state",
        fetch_sources=factory_copy_sources(dossier) if demo.location == "local" else None,
        owner=f"job-{str(ctx.job_id)[:8]}",
        progress=ctx.progress,
    ) as session:
        ctx.heartbeat()
        reader = GitReader(session.copy.runtime, demo.path)
        code = code_view_from_git(reader, dossier.base_sha, dossier.head_sha, dossier.raw_statement)
        walk = None
        if session.running:
            from gtaf_factory.orchestrator.self_improve.live.walk.service import run_walk_on_app

            try:
                walk = run_walk_on_app(
                    dossier=dossier,
                    demo=demo,
                    session=session,
                    code=code,
                    out_dir=evidence,
                    budget=budget,
                    settings=cfg,
                    progress=ctx.progress,
                )
            except BudgetExceeded:
                raise
            except Exception as exc:  # noqa: BLE001 - the judge still gets the rest
                logger.warning("Browser walk failed: %s", exc)
                ctx.progress(f"Browser walk could not run: {exc}")
        ctx.heartbeat()
    live = _live_view(session, walk, evidence, cfg.self_improve_max_judge_images)
    return code, live


def run_evaluation_job(
    ctx: JobContext,
    *,
    si_settings: SelfImproveSettings | None = None,
    session_factory=None,  # type: ignore[no-untyped-def]
) -> uuid.UUID | None:
    cfg = si_settings or load_self_improve_settings()
    if session_factory is None:
        from gtaf_factory.database.session import SessionLocal

        session_factory = SessionLocal
    budget = CostBudget(cfg.self_improve_max_cost_usd_per_workflow)

    with session_factory() as db:
        workflow = db.get(Workflow, ctx.workflow_id)
        if workflow is None:
            raise SkipJob("the workflow no longer exists")
        state = str(getattr(workflow.current_state, "value", workflow.current_state))
        if state in SKIP_STATES:
            raise SkipJob(f"the workflow is {state}")
        ctx.progress("Collecting the whole workflow (request, PM, design, attempts, CI, review)...")
        dossier = build_dossier(db, ctx.workflow_id)

    demo = demo_config_for(dossier.project_path) if dossier.project_path else None
    remote = str(ctx.payload.get("git_remote") or "").strip()
    if demo is not None and remote:
        # A run against a local bare remote (devtools/self_improve_e2e.py) fetches from there.
        demo = demo.model_copy(update={"git_remote": remote})
    code: CodeView | None = None
    live: LiveView | None = None
    can_run = bool(
        dossier.reached_mr
        and dossier.base_sha
        and dossier.head_sha
        and demo is not None
        and demo.runs_live
        and not demo.problems()
    )
    if can_run:
        assert demo is not None
        try:
            code, live = _judge_live(ctx, dossier, demo, cfg, budget)
        except DemoCopyError as exc:
            # Could not even use the copy (busy, missing commit, restore trouble): judge from the
            # stored record, and say why in the report.
            ctx.progress(f"Demo copy unavailable ({exc}); judging from the stored record.")
            live = LiveView(status="not_run_live", text=f"NOT RUN LIVE: demo copy step {exc}")
    else:
        reason = (
            "the workflow did not reach a merge request"
            if not dossier.reached_mr
            else "no web demo copy is configured for this repository"
            if demo is None or not demo.runs_live
            else "; ".join(demo.problems()) or "the change has no commits to apply"
        )
        live = LiveView(status="not_run_live", text=f"NOT RUN LIVE: {reason}.")
    if code is None:
        code = code_view_from_factory_copy(dossier)
        if code is not None:
            ctx.progress("Read the final code from the factory's local copy.")
    if code is None:
        code = code_view_from_dossier(dossier)

    with session_factory() as db:
        ctx.heartbeat()
        outcome = evaluate_workflow(
            db,
            dossier=dossier,
            code=code,
            live=live,
            budget=budget,
            si_settings=cfg,
            app_config=app_settings,
            progress=ctx.progress,
        )
        ctx.progress(
            f"Score {outcome.score}/100 ({'meets' if outcome.meets_bar else 'below'} the bar "
            f"of {cfg.self_improve_pass_threshold}); spent ${budget.spent_usd:.4f}."
        )
        if live is not None and live.evidence_dir:
            Path(live.evidence_dir, "evaluation.json").write_text(
                json.dumps(outcome.content, indent=2), encoding="utf-8"
            )
        if not outcome.meets_bar:
            _diagnose(db, ctx, dossier, budget)
    return outcome.artefact_id


def _diagnose(db, ctx: JobContext, dossier: WorkflowDossier, budget: CostBudget) -> None:  # type: ignore[no-untyped-def]
    from gtaf_factory.orchestrator.self_improve.diagnose import diagnose_failed_evaluation
    from gtaf_factory.orchestrator.self_improve.publisher import FactoryRepoPublisher

    try:
        budget.check("diagnosing the blamed stage")
    except BudgetExceeded as exc:
        ctx.progress(str(exc))
        return
    try:
        has_open = bool(FactoryRepoPublisher().list_open_self_improve_mrs())
    except Exception:  # noqa: BLE001 - no token or no network: treat as none open
        has_open = False
    ctx.progress("Below the bar: finding which factory stage caused it...")
    try:
        diag = diagnose_failed_evaluation(
            db,
            workflow_id=dossier.workflow_id,
            repository_name=dossier.project_path or "unknown",
            has_open_factory_mr=has_open,
            factory_root=Path(__file__).resolve().parents[3],
            app_config=app_settings,
        )
    except Exception as exc:  # noqa: BLE001 - the evaluation itself is already stored
        logger.warning("Diagnosis failed: %s", exc)
        ctx.progress(f"Diagnosis failed: {exc}. Run /improve later to retry.")
        db.rollback()
        return
    budget.add(diag.cost_usd)
    ctx.progress(
        f"Finding queued (blamed stage: {diag.proposal_content.get('blamed_stage')}). "
        f"{diag.trigger.reason} Review it with /improve."
    )
