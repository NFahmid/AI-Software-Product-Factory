"""Driving one workflow to its next human decision, or its end, from whatever state it is in.

The loop reads the workflow's state from the database (the only source of truth) and runs the one
thing that state calls for, exactly as ``scripts/run_e2e.py`` does against the API:

    NEW / PM_RUNNING            run the PM agent (a first run or a revision)
    AWAITING_PRODUCT_APPROVAL   the product decision gate (a human)
    APPROVED_FOR_DESIGN ...     run the Design agent and the readiness gate (with the design
                                gate on: stop after the design, and a human decides it first)
    READY_FOR_IMPLEMENTATION .. Engineering, CI, Review, Draft MR (``gtaf_factory.cli.delivery``)
    AWAITING_CHANGE_APPROVAL    the risky-change gate (a human), before CI
    HUMAN_INTERVENTION_REQUIRED the escalation gate (a human)
    anything else               show how it ended

Because it works from stored state, "resume" is the same loop started later. It never moves a
workflow by itself except through the shared stage functions and the services; the only decisions it
records are the ones ``gtaf_factory.cli.gates`` records after a person chose them.
"""

from __future__ import annotations

import uuid
from typing import Any

from rich.console import Group
from rich.text import Text

from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.control import OpenWorkflow, QuitApp
from gtaf_factory.cli.delivery import DeliveryRunner
from gtaf_factory.cli.design import load_design
from gtaf_factory.cli.errors import describe_error
from gtaf_factory.cli.gates import GateOutcome
from gtaf_factory.cli.interrupts import InterruptGuard
from gtaf_factory.cli.local_copy_end import offer_version_decisions
from gtaf_factory.cli.stack_gate import StackOutcome
from gtaf_factory.cli.stage_failure import STAGE_LABELS
from gtaf_factory.cli.stage_resume_gate import RESUME
from gtaf_factory.cli.stages import failure_report
from gtaf_factory.cli.ui.design_card import render_design_card
from gtaf_factory.cli.ui.design_stream import DesignStreamView
from gtaf_factory.cli.ui.failure_card import render_failure_report
from gtaf_factory.cli.ui.screen import workflow_screen
from gtaf_factory.cli.ui.stream import StreamView
from gtaf_factory.cli.ui.summary import render_workflow_summary
from gtaf_factory.cli.ui.tracker import PipelineTracker
from gtaf_factory.cli.wiring import build_graph_deps
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.orchestrator.costs import CostSummaryService
from gtaf_factory.orchestrator.design.approval_need import workflow_design_approval_reasons
from gtaf_factory.orchestrator.design.exceptions import DesignGenerationFailedError
from gtaf_factory.orchestrator.pm.exceptions import PMGenerationFailedError
from gtaf_factory.orchestrator.repo_profile.service import StackOnboardingRequired
from gtaf_factory.orchestrator.stage_resume import (
    StageResumeRefusedError,
    check_stage_resume,
    prepare_stage_resume,
)
from gtaf_factory.orchestrator.transient import paused_stage
from gtaf_factory.orchestrator.workflows.drive_lease import drive_lease
from gtaf_factory.orchestrator.workflows.stages import run_design_stage, run_pm_stage

MAX_STEPS = 40

PM_STATES = {WorkflowState.NEW, WorkflowState.PM_RUNNING}
DESIGN_STATES = {
    WorkflowState.APPROVED_FOR_DESIGN,
    WorkflowState.DESIGN_RUNNING,
    WorkflowState.DESIGN_COMPLETE,
}
#: States from which the delivery half (Engineering .. Draft MR) continues.
DELIVERY_STATES = {
    WorkflowState.READY_FOR_IMPLEMENTATION,
    WorkflowState.CHANGES_REQUIRED,
    WorkflowState.ENGINEERING_RUNNING,
    WorkflowState.CI_RUNNING,
    WorkflowState.REVIEW_RUNNING,
    WorkflowState.REVIEW_PASSED,
}
#: A person decides, or a failed engineering run may be resumed: ``DeliveryRunner`` handles both.
HANDS_ON_STATES = {WorkflowState.HUMAN_INTERVENTION_REQUIRED, WorkflowState.FAILED}


class WorkflowDriver:
    def __init__(self, ctx: CliContext) -> None:
        self.ctx = ctx

    # ----- the loop ---------------------------------------------------------------------------

    def drive(self, workflow_id: uuid.UUID) -> None:
        ctx = self.ctx
        ctx.current_workflow = workflow_id
        workflow_screen(ctx, workflow_id)  # a clean screen for this workflow's run
        # A workflow runs on the repository it was created on; its tokens must be at hand.
        from gtaf_factory.cli.screens.repos import ensure_workflow_credentials

        if not ensure_workflow_credentials(ctx, workflow_id):
            self._waiting(workflow_id, "waiting for its repository's credentials")
            return
        with drive_lease(ctx.session, workflow_id) as held:
            if not held:
                ctx.console.print(
                    f"Workflow {str(workflow_id)[:8]} is being run by another process right now "
                    "(full automation, or another terminal). Open it again when that run stops.",
                    style="warn",
                    markup=False,
                )
                return
            self._drive_steps(workflow_id)

    def _drive_steps(self, workflow_id: uuid.UUID) -> None:
        ctx = self.ctx
        shown: WorkflowState | None = None
        for _ in range(MAX_STEPS):
            if ctx.stop_requested():
                self._waiting(workflow_id, "stopped before its next step")
                return
            state = self.read_state(workflow_id)
            if state is not shown and state not in DELIVERY_STATES:
                shown = state
                self._show_tracker(state)
            try:
                if state in PM_STATES:
                    if not self._run_pm_or_stack(workflow_id):
                        return
                elif state is WorkflowState.AWAITING_PRODUCT_APPROVAL:
                    outcome = ctx.decider.product(ctx, workflow_id)
                    if outcome is GateOutcome.LATER:
                        self._waiting(workflow_id, "waiting for your product decision")
                        return
                    if outcome in (GateOutcome.REJECTED, GateOutcome.CANCELLED):
                        self.finish(workflow_id)
                        return
                elif state is WorkflowState.DESIGN_COMPLETE and self._design_gate_on(workflow_id):
                    outcome = ctx.decider.design(ctx, workflow_id)
                    if outcome is GateOutcome.LATER:
                        self._waiting(workflow_id, "waiting for your design decision")
                        return
                    if outcome is GateOutcome.REJECTED:
                        self.finish(workflow_id)
                        return
                    if outcome is GateOutcome.APPROVED:
                        # The design is stored: only the deterministic readiness check is left.
                        self._run_design(workflow_id, hold=False, show=False)
                    # REVISION_REQUESTED: the workflow is DESIGN_RUNNING; the next step runs it.
                elif state in DESIGN_STATES:
                    self._run_design(workflow_id, hold=self._design_gate_on(workflow_id))
                elif state is WorkflowState.AWAITING_CHANGE_APPROVAL:
                    # A pushed change set with risky parts waits for a person before CI.
                    outcome = ctx.decider.change_set(ctx, workflow_id)
                    if outcome is GateOutcome.LATER:
                        self._waiting(workflow_id, "waiting for your decision on a risky change")
                        return
                    if outcome is GateOutcome.CANCELLED:
                        self.finish(workflow_id)
                        return
                    # APPROVED -> CI_RUNNING, REVISION_REQUESTED -> CHANGES_REQUIRED: deliver on.
                elif state is WorkflowState.FAILED and self._failed_early(workflow_id):
                    # PM or Design failed: offer to run that stage again (no engineering yet).
                    if not self._resume_early_stage(workflow_id):
                        return
                elif state in DELIVERY_STATES | HANDS_ON_STATES:
                    if not ctx.decider.cost_cap(ctx, workflow_id):
                        self._waiting(workflow_id, "stopped at its cost cap; resume to add more")
                        return
                    if not self._delivery(workflow_id, state):
                        return
                else:
                    self.finish(workflow_id)
                    return
            except KeyboardInterrupt:
                self._stopped(workflow_id)
                return
            except (QuitApp, OpenWorkflow, EOFError):
                raise
            except (PMGenerationFailedError, DesignGenerationFailedError) as exc:
                # A temporary cause (the model provider did not answer) pauses the stage instead
                # of failing the workflow: say why and offer to try again now.
                if not getattr(exc, "paused", False):
                    self.report_error(exc)
                    return
                if self.offer_retry_after_pause(workflow_id):
                    continue
                return
            except Exception as exc:  # noqa: BLE001 - shown as a friendly error, never a traceback
                self.report_error(exc)
                return
            if self.read_state(workflow_id) is state and state in PM_STATES | DESIGN_STATES:
                ctx.console.print(
                    f"The workflow did not advance from {state.value}; stopping here.",
                    style="warn",
                    markup=False,
                )
                return
        ctx.console.print("Stopped after many steps; resume to go on.", style="warn")

    def _show_tracker(self, state: WorkflowState) -> None:
        """Where the workflow is in the pipeline (the delivery half draws its own live tracker)."""
        tracker = PipelineTracker(self.ctx.glyphs)
        tracker.sync(state)
        self.ctx.console.print(tracker.render())

    def read_state(self, workflow_id: uuid.UUID) -> WorkflowState:
        with self.ctx.session() as db:
            workflow = db.get(Workflow, workflow_id)
            if workflow is None:
                raise LookupError(f"No workflow {workflow_id}.")
            db.refresh(workflow)
            return workflow.current_state

    # ----- stages -----------------------------------------------------------------------------

    def _guard(self, view: Any = None) -> InterruptGuard:
        ctx = self.ctx
        return InterruptGuard(
            lambda: ctx.prompter.confirm("Stop and leave the workflow resumable?"),
            pause=view.pause if view else lambda: None,
            resume=view.resume if view else lambda: None,
            install=ctx.prompter.interactive,
        )

    def _run_pm_or_stack(self, workflow_id: uuid.UUID) -> bool:
        """Run the PM stage; a repository whose stack the sandbox lacks goes to the stack gate
        first, and the stage runs again once the stack works. False: stop here, the workflow
        waits (nothing failed)."""
        try:
            self._run_pm(workflow_id)
            return True
        except StackOnboardingRequired as required:
            outcome = self.ctx.decider.stack(self.ctx, workflow_id, required)
            if outcome is not StackOutcome.READY:
                self._waiting(workflow_id, "waiting for its tech stack to be set up")
                return False
            try:
                self._run_pm(workflow_id)
            except StackOnboardingRequired as again:
                # The gate said the stack works but the profile step still disagrees: stop and
                # wait (nothing failed) rather than mark the workflow FAILED.
                self.ctx.console.print(
                    f"The profile step still cannot build or test {', '.join(again.languages)}. "
                    "The workflow is paused, not failed.",
                    style="err",
                    markup=False,
                )
                self._waiting(workflow_id, "waiting for its tech stack to be set up")
                return False
            return True

    def _run_pm(self, workflow_id: uuid.UUID) -> None:
        ctx = self.ctx
        ctx.config_check()
        view = StreamView(ctx.console, ctx.glyphs, plain=ctx.plain)
        with ctx.session() as db:
            deps = build_graph_deps(ctx, db, progress=view, workflow_id=workflow_id)
            with view, self._guard(view):
                run_pm_stage(deps, ctx.checkpointer, workflow_id)

    def _design_gate_on(self, workflow_id: uuid.UUID) -> bool:
        """The design gate: on when the person turned it on, or when the story changes existing
        behaviour or names things the repository does not have (WS2), whatever the setting."""
        with self.ctx.session() as db:
            reasons = workflow_design_approval_reasons(db, workflow_id)
        return bool(self.ctx.decider.design_gate_on(self.ctx, workflow_id, list(reasons or [])))

    def _run_design(self, workflow_id: uuid.UUID, *, hold: bool = False, show: bool = True) -> None:
        """Run the Design agent (and, unless ``hold``, the readiness gate that moves on).

        ``hold`` stops at ``DESIGN_COMPLETE`` so a person can decide the design first (the design
        gate); the gate then shows the design itself. ``show`` prints the design after the run.
        """
        ctx = self.ctx
        ctx.config_check()
        view = DesignStreamView(ctx.console, ctx.glyphs, plain=ctx.plain)
        with ctx.session() as db:
            deps = build_graph_deps(ctx, db, progress=view, workflow_id=workflow_id)
            try:
                with view, self._guard(view):
                    run_design_stage(deps, ctx.checkpointer, workflow_id, advance=not hold)
            except Exception:
                # The live panel is gone now: keep every failed attempt's reason on screen.
                for line in view.failure_summary():
                    ctx.console.print(line, style="warn", markup=False, highlight=False)
                raise
            if hold or not show:
                return
            shown = load_design(db, workflow_id)
            ctx.console.print(
                render_design_card(
                    shown.design,
                    shown.story,
                    ctx.glyphs,
                    shown.version,
                    run=shown.run,
                    revision_comments=shown.revision_comments,
                    attachments=shown.attachments,
                )
            )

    def _delivery(self, workflow_id: uuid.UUID, state: WorkflowState) -> bool:
        """Run the delivery half or the escalation gate. True: go on looping; False: stop here."""
        return DeliveryRunner(self.ctx, self).run(workflow_id, state)

    # ----- outcomes ---------------------------------------------------------------------------

    def _failed_early(self, workflow_id: uuid.UUID) -> bool:
        """The workflow failed in PM or Design (a stage before engineering)."""
        with self.ctx.session() as db:
            try:
                plan = check_stage_resume(db, workflow_id, policy=self.ctx.policy_factory())
            except StageResumeRefusedError:
                return False
        return plan.stage in ("pm", "design")

    def _resume_early_stage(self, workflow_id: uuid.UUID) -> bool:
        """Offer to run the failed PM or Design stage again; True when it was resumed."""
        ctx = self.ctx
        with ctx.session() as db:
            plan = check_stage_resume(db, workflow_id, policy=ctx.policy_factory())
            if ctx.decider.stage_resume(ctx, workflow_id, plan) != RESUME:
                label = STAGE_LABELS.get(plan.stage, plan.stage)
                self._waiting(workflow_id, f"failed in {label}; it can be resumed")
                return False
            prepare_stage_resume(
                db, workflow_id, by=ctx.actor.actor_id, policy=ctx.policy_factory()
            )
            db.commit()
        return True

    def offer_retry_after_pause(self, workflow_id: uuid.UUID) -> bool:
        """A stage paused on a temporary failure (``gtaf_factory.orchestrator.transient``): show
        why, and offer to run it again now. True: try again (the loop goes on from the same
        state); False: leave it paused (it resumes from there any time), or nothing is paused."""
        ctx = self.ctx
        with ctx.session() as db:
            pause = paused_stage(db, workflow_id)
            report = failure_report(db, workflow_id) if pause is not None else None
        if pause is None:
            return False
        stage = str(pause.get("stage") or "")
        label = STAGE_LABELS.get(stage, stage or "this stage")
        if report is not None:
            ctx.console.print(render_failure_report(report, ctx.glyphs))
        why = f"paused in {label} on a temporary problem (nothing was lost)"
        if ctx.decider.retry_after_pause(ctx, workflow_id, label):
            ctx.console.print(f"Trying {label} again.", style="muted", markup=False)
            return True
        self._waiting(workflow_id, why)
        return False

    def _waiting(self, workflow_id: uuid.UUID, why: str) -> None:
        self.ctx.console.print(
            f"Workflow {str(workflow_id)[:8]} is {why}. Resume it any time "
            f"(menu → Resume, or /resume {str(workflow_id)[:8]}).",
            style="muted",
            markup=False,
        )

    def _stopped(self, workflow_id: uuid.UUID) -> None:
        state = self.read_state(workflow_id)
        self.ctx.console.print(
            f"{self.ctx.glyphs.failed} Stopped. Workflow {str(workflow_id)[:8]} is at {state.value}"
            " and resumes from there (menu → Resume).",
            style="warn",
            markup=False,
        )

    def finish(self, workflow_id: uuid.UUID) -> None:
        """How the workflow ended, and what it cost."""
        ctx = self.ctx
        state = self.read_state(workflow_id)
        ok = state in (
            WorkflowState.AWAITING_HUMAN_REVIEW,
            WorkflowState.DRAFT_MR_CREATED,
            WorkflowState.MR_MERGED,
        )
        style = "ok" if ok else "warn" if state is not WorkflowState.FAILED else "err"
        with ctx.session() as db:
            cost = CostSummaryService(db).for_workflow(workflow_id)
        ctx.console.print(
            Group(
                Text(f"Workflow {str(workflow_id)[:8]} ended: {state.value}", style=style),
                render_workflow_summary(cost, ctx.glyphs),
            )
        )
        offer_version_decisions(ctx, workflow_id, state.value)

    def report_error(self, exc: BaseException) -> None:
        ctx = self.ctx
        friendly = describe_error(exc, debug=ctx.options.debug)
        ctx.console.print(
            f"{ctx.glyphs.failed} {friendly.headline} [{friendly.category}]",
            style="err",
            markup=False,
        )
        if friendly.hint:
            ctx.console.print(friendly.hint, style="muted", markup=False)
        if ctx.options.debug:
            ctx.console.print(friendly.details, markup=False)
            return
        if ctx.prompter.interactive:
            try:
                if ctx.prompter.confirm("Show details?"):
                    ctx.console.print(friendly.details, style="muted", markup=False)
            except (KeyboardInterrupt, EOFError):
                pass
