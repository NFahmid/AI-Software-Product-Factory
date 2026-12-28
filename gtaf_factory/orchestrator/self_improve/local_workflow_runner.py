"""Run a complete factory workflow locally against a local target repo folder (zero remote noise)."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.cli.bootstrap import build_context
from gtaf_factory.cli.driver import (
    DELIVERY_STATES,
    DESIGN_STATES,
    HANDS_ON_STATES,
    PM_STATES,
    WorkflowDriver,
)
from gtaf_factory.cli.gates import _record
from gtaf_factory.cli.screens.new_workflow import quick_workflow
from gtaf_factory.cli.settings import CliOptions
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.database.config import Settings
from gtaf_factory.database.config import settings as app_settings
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.engineering.delivery import DeliveryStack, build_delivery_stack
from gtaf_factory.engineering.local_remote import (
    create_fixture_remote,
    local_gitlab_service,
    local_gitlab_settings,
)
from gtaf_factory.factory_common.progress import ProgressSink
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.costs import CostSummaryService
from gtaf_factory.orchestrator.engineer.run_models import EngineeringSettings
from gtaf_factory.orchestrator.repo_profile.factory import build_repo_profile_service
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.policy_engine.loader import default_workspace_root

DONE_STATES = frozenset({WorkflowState.AWAITING_HUMAN_REVIEW, WorkflowState.DRAFT_MR_CREATED})
_PUSH_PROMPTS = ("Push and open a Draft MR?", "Turn push on for this session")


@dataclass(frozen=True)
class LocalWorkflowRunResult:
    workflow_id: uuid.UUID
    final_state: WorkflowState
    bare_repo: Path
    scratch_dir: Path
    base_sha: str
    head_sha: str | None
    source_branch: str | None
    cost_usd: Decimal
    duration_minutes: float
    note: str = ""

    def cleanup_bare(self) -> None:
        shutil.rmtree(self.scratch_dir, ignore_errors=True)


class _LocalAutoGatePrompter:
    """Approves local sample workflow push/stage gates while leaving real escalations explicit."""

    interactive = False

    def confirm(self, message: str, *, default: bool = False) -> bool:
        if message.startswith(_PUSH_PROMPTS) or message.startswith("Show details?"):
            return True
        return default

    def select(
        self,
        title: str,
        options: Sequence[Option],
        *,
        default: int = 0,
        footer: bool = True,
        hotkeys: Mapping[str, str] | None = None,
        allow_space: bool = False,
        hint: str | None = None,
        long_numbers: bool = False,
    ) -> str:
        if options:
            return options[default].key
        raise RuntimeError(f"Unexpected interactive select during local run: {title}")

    def text(self, message: str, *, default: str = "", commands: bool = True) -> str:
        return default

    def multiline(self, message: str, *, hint: str = "", initial: str = "") -> str:
        return initial

    def secret(self, message: str) -> str:
        return ""


def _docker_image_exists(tag: str) -> bool:
    try:
        proc = subprocess.run(  # noqa: S603
            ["docker", "image", "inspect", tag],
            capture_output=True,
            timeout=10,
            check=False,
        )
        return proc.returncode == 0
    except OSError:
        return False


def _git_rev_parse(bare: Path, ref: str) -> str | None:
    proc = subprocess.run(  # noqa: S603
        ["git", "rev-parse", "--verify", ref],
        cwd=bare,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def run_local_repo_workflow(
    *,
    local_repo: Path,
    problem_statement: str,
    project_path: str = "acme/bookreader/bookreader-web",
    base_branch: str = "dev",
    app_config: Settings = app_settings,
) -> LocalWorkflowRunResult:
    """Seed a clean bare remote from ``local_repo`` and drive one full workflow against it."""
    resolved_local = local_repo.resolve()
    if not resolved_local.is_dir():
        raise FileNotFoundError(f"Local target repository not found: {resolved_local}")

    ws_root = str(default_workspace_root())
    Path(ws_root).mkdir(parents=True, exist_ok=True)
    scratch_dir = Path(tempfile.mkdtemp(prefix="local-target-remote-", dir=ws_root))
    bare = create_fixture_remote(resolved_local, scratch_dir, base_branch=base_branch)
    base_sha = _git_rev_parse(bare, f"refs/heads/{base_branch}") or ""

    engine = PolicyEngine.from_directory(None, workspace_root=ws_root)
    gl_settings = local_gitlab_settings(ws_root, project_path=project_path, base_branch=base_branch)
    gl_service = local_gitlab_service(
        bare, gl_settings, engine, base_branch=base_branch, allow_mrs=True
    )
    eng_settings = EngineeringSettings(
        engineering_allowed_projects=project_path,
    )

    effective_app = app_config
    if effective_app.ui_preview_enabled and not _docker_image_exists(
        effective_app.preview_sandbox_image
    ):
        effective_app = effective_app.model_copy(update={"ui_preview_enabled": False})

    ctx = build_context(CliOptions(plain=True, repo="default", allow_push=True))
    ctx.prompter = _LocalAutoGatePrompter()
    ctx.targets = None
    ctx.local_copies = None
    ctx.settings = effective_app

    def _local_profile_factory(
        db: Session, llm_factory: Any, *, progress: ProgressSink | None = None, **_: Any
    ) -> Any:
        return build_repo_profile_service(
            db,
            llm_factory,
            config=effective_app,
            gitlab_settings=gl_settings,
            gitlab_service=gl_service,
            engineering_settings=eng_settings,
            policy=engine,
            stack_onboarding=True,
            progress=progress,
        )

    def _local_delivery_factory(
        db: Session, progress: ProgressSink | None = None, **_: Any
    ) -> DeliveryStack:
        return build_delivery_stack(
            db,
            eng=eng_settings,
            gl=gl_settings,
            gitlab_service=gl_service,
            progress=progress,
            app=effective_app,
        )

    ctx.repo_profile_factory = _local_profile_factory
    ctx.delivery_factory = _local_delivery_factory
    ctx.delivery_config_check = lambda: []

    driver = WorkflowDriver(ctx)
    started = datetime.now(UTC)
    workflow_id = quick_workflow(ctx, problem_statement)
    if workflow_id is None:
        shutil.rmtree(scratch_dir, ignore_errors=True)
        raise RuntimeError("Failed to create workflow from problem statement.")

    ctx.current_workflow = workflow_id
    design_approved = False
    note = ""

    for _step in range(40):
        state = driver.read_state(workflow_id)
        if state in DONE_STATES:
            break
        try:
            if state in PM_STATES:
                if not driver._run_pm_or_stack(workflow_id):  # noqa: SLF001
                    note = "PM stage did not complete"
                    break
            elif state is WorkflowState.AWAITING_PRODUCT_APPROVAL:
                if not _record(
                    ctx,
                    workflow_id,
                    "approve",
                    "Approved for local sample workflow execution.",
                ):
                    note = "Product approval refused by policy"
                    break
            elif state in DESIGN_STATES:
                gate = driver._design_gate_on(workflow_id)  # noqa: SLF001
                if state is WorkflowState.DESIGN_COMPLETE and gate and not design_approved:
                    if not _record(
                        ctx,
                        workflow_id,
                        "approve",
                        "Design approved for local sample workflow execution.",
                        gate="design",
                    ):
                        note = "Design approval refused by policy"
                        break
                    design_approved = True
                    driver._run_design(workflow_id, hold=False, show=False)  # noqa: SLF001
                else:
                    driver._run_design(workflow_id, hold=gate and not design_approved)  # noqa: SLF001
            elif state in DELIVERY_STATES | HANDS_ON_STATES:
                if state in {WorkflowState.FAILED, WorkflowState.HUMAN_INTERVENTION_REQUIRED}:
                    note = note or f"Stopped at {state.value}"
                    break
                if not driver._delivery(workflow_id, state):  # noqa: SLF001
                    after = driver.read_state(workflow_id)
                    if after is state or after not in DELIVERY_STATES | DONE_STATES:
                        note = note or f"Delivery ended at {after.value}"
                        break
            else:
                note = f"Stopped in state {state.value}"
                break
        except Exception as exc:  # noqa: BLE001
            note = f"{type(exc).__name__}: {str(exc)[:240]}"
            break
        if driver.read_state(workflow_id) is state and state in PM_STATES | DESIGN_STATES:
            note = f"Did not advance from {state.value}"
            break

    final_state = driver.read_state(workflow_id)
    head_sha: str | None = None
    source_branch: str | None = None

    with ctx.session() as db:
        cost = CostSummaryService(db).for_workflow(workflow_id).total_cost_usd
        rows = ArtefactService(db).get_for_workflow(workflow_id)
        eng_runs = [a for a in rows if a.type is ArtefactType.ENGINEERING_RUN]
        if eng_runs:
            latest_run = max(eng_runs, key=lambda a: (a.created_at, a.version)).content
            source_branch = (
                str(latest_run.get("branch_name") or latest_run.get("branch") or "").strip() or None
            )
            commit_val = str(latest_run.get("commit_sha") or "").strip()
            if commit_val:
                head_sha = commit_val

    if head_sha is None and source_branch:
        head_sha = _git_rev_parse(bare, f"refs/heads/{source_branch}")
    if head_sha is None:
        # Check if any ai-factory/* branch was pushed in bare
        proc = subprocess.run(  # noqa: S603
            [
                "git",
                "for-each-ref",
                "--format=%(refname:short) %(objectname)",
                "refs/heads/ai-factory/",
            ],
            cwd=bare,
            capture_output=True,
            text=True,
            check=False,
        )
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        if lines:
            parts = lines[-1].split()
            if len(parts) == 2:
                source_branch, head_sha = parts[0], parts[1]

    minutes = round((datetime.now(UTC) - started).total_seconds() / 60.0, 2)
    return LocalWorkflowRunResult(
        workflow_id=workflow_id,
        final_state=final_state,
        bare_repo=bare,
        scratch_dir=scratch_dir,
        base_sha=base_sha,
        head_sha=head_sha,
        source_branch=source_branch,
        cost_usd=cost,
        duration_minutes=minutes,
        note=note,
    )
