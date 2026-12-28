"""The human gates. This is the only CLI module that records a human decision.

Every decision here follows one rule: **it is recorded only after the person chose it at a
prompt in this very call.** There is no flag, environment variable, default answer or
non-interactive path that approves, rejects, revises, cancels or resolves anything; end of input
and Ctrl+C at a prompt are raised or read as "decide later", never as a choice. A test scans the
CLI for any other caller of these service methods.

Recording is delegated unchanged to ``WorkflowService``, after the shared policy check
(``enforce_product_decision``), with the actor id recorded exactly as the API records it.
"""

from __future__ import annotations

import enum
import uuid

from rich.console import RenderableType
from rich.markdown import Markdown
from rich.syntax import Syntax

from gtaf_factory.cli.auto_setup import auto_actor, auto_setup
from gtaf_factory.cli.commands import run_command
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.design import load_design
from gtaf_factory.cli.product import load_product
from gtaf_factory.cli.ui.cards import product_json, product_markdown, render_product_card
from gtaf_factory.cli.ui.design_card import design_json, render_design_card
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.cli.ui.screen import workflow_screen
from gtaf_factory.cli.ui.stage_cards import render_escalation
from gtaf_factory.database.models.validation_config_draft import ValidationConfigStatus
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.design.markdown import render_design_markdown
from gtaf_factory.orchestrator.engineer.resume import DEFAULT_GRANT, ResumeBudget, ResumeOverride
from gtaf_factory.orchestrator.validation_configs.service import ValidationConfigService
from gtaf_factory.orchestrator.workflows.decisions import (
    enforce_design_decision,
    enforce_product_decision,
)
from gtaf_factory.orchestrator.workflows.intervention import (
    DEFAULT_GRANTED_ITERATIONS,
    InterventionDecision,
    InterventionNotAllowedError,
    InvalidInterventionError,
)
from gtaf_factory.orchestrator.workflows.service import WorkflowService
from gtaf_factory.policy_engine import PolicyEngine, PolicyViolationError


class GateOutcome(enum.StrEnum):
    APPROVED = "approved"
    REJECTED = "rejected"
    REVISION_REQUESTED = "revision_requested"
    CANCELLED = "cancelled"
    LATER = "later"  # nothing was decided; the workflow waits


PRODUCT_OPTIONS = [
    Option("approve", "Approve", "continue to Design"),
    Option("reject", "Reject", "end the workflow"),
    Option("revise", "Request revision", "send it back to the PM agent with your comment"),
    Option("cancel", "Cancel workflow", "stop it for good"),
    Option("json", "View raw JSON"),
    Option("markdown", "View as markdown"),
    Option("later", "Decide later", "back to the menu; resume it any time"),
]


def _optional_comment(ctx: CliContext, message: str) -> str | None:
    answer = ctx.prompter.text(message, commands=False).strip()
    return answer or None


def _enforce(ctx: CliContext, gate: str, decision: str, comment: str | None, wid: str) -> None:
    """The shared policy check of the gate (``gate`` is "product" or "design")."""
    check = enforce_design_decision if gate == "design" else enforce_product_decision
    check(ctx.policy_factory(), decision, comment, wid)


def _required_comment(
    ctx: CliContext, workflow_id: uuid.UUID, decision: str, gate: str = "product"
) -> str | None:
    """A non-empty comment, or None if the person backs out (Ctrl+C). Empty is refused."""
    while True:
        try:
            comment = ctx.prompter.text("What should change? (required)", commands=False).strip()
        except KeyboardInterrupt:
            return None
        try:
            _enforce(ctx, gate, decision, comment, str(workflow_id))
        except PolicyViolationError as exc:
            ctx.console.print(f"{exc.message}", style="err", markup=False)
            continue
        return comment


def _apply(
    service: WorkflowService,
    decision: str,
    workflow_id: uuid.UUID,
    actor: str,
    comment: str | None,
    gate: str = "product",
) -> None:
    """The one place a product or design decision reaches the service, with the actor recorded as
    the API records it (``approved_by`` / ``rejected_by`` / ``requested_by`` / ``cancelled_by``)."""
    if gate == "design":
        if decision == "approve":
            service.approve_design(workflow_id, approved_by=actor, comment=comment)
        elif decision == "reject":
            service.reject_design(workflow_id, rejected_by=actor, comment=comment)
        elif decision == "request_revision":
            assert comment is not None  # the policy check refuses an empty revision comment
            service.request_design_revision(workflow_id, requested_by=actor, comment=comment)
        else:  # pragma: no cover - only the three calls above exist
            raise ValueError(f"unknown design decision {decision!r}")
        return
    if decision == "approve":
        service.approve_product(workflow_id, approved_by=actor, comment=comment)
    elif decision == "reject":
        service.reject_product(workflow_id, rejected_by=actor, comment=comment)
    elif decision == "request_revision":
        assert comment is not None  # the policy check refuses an empty revision comment
        service.request_product_revision(workflow_id, requested_by=actor, comment=comment)
    elif decision == "cancel":
        service.cancel_workflow(workflow_id, cancelled_by=actor, comment=comment)
    else:  # pragma: no cover - only the four calls above exist
        raise ValueError(f"unknown product decision {decision!r}")


def _record(
    ctx: CliContext,
    workflow_id: uuid.UUID,
    decision: str,
    comment: str | None,
    gate: str = "product",
) -> bool:
    """Policy check, then the service call and the commit, as the API route does.

    Returns False (and says why) when the policy refuses; a state conflict propagates.
    """
    try:
        _enforce(ctx, gate, decision, comment, str(workflow_id))
    except PolicyViolationError as exc:
        ctx.console.print(f"Refused by policy: {exc.message}", style="err", markup=False)
        return False
    with ctx.session() as db:
        service = WorkflowService(db)
        _apply(service, decision, workflow_id, ctx.actor.actor_id, comment, gate)
        service.commit()
    return True


def product_gate(ctx: CliContext, workflow_id: uuid.UUID) -> GateOutcome:
    """Show the PM output and let the person decide. Loops until a decision or "decide later"."""
    actor = ctx.actor.actor_id
    redraw = True  # a clean screen for the card; not after a message the person must still read
    extra: RenderableType | None = None  # a view (raw JSON, markdown) kept below the card
    while True:
        with ctx.session() as db:
            view = load_product(db, workflow_id)
        if redraw:
            workflow_screen(ctx, workflow_id, WorkflowState.AWAITING_PRODUCT_APPROVAL)
            ctx.console.print(render_product_card(view, ctx.glyphs))
            if extra is not None:
                ctx.console.print(extra)
        extra, redraw = None, True
        try:
            choice = ctx.prompter.select(
                "Your decision", PRODUCT_OPTIONS, default=len(PRODUCT_OPTIONS) - 1
            )
        except KeyboardInterrupt:
            return GateOutcome.LATER  # Ctrl+C at the menu decides nothing
        if choice.startswith("/"):
            run_command(ctx, choice)
            redraw = False  # its output stays above the menu
            continue

        if choice == "json":
            extra = Syntax(product_json(view), "json", word_wrap=True)
        elif choice == "markdown":
            extra = Markdown(product_markdown(view))
        elif choice == "later":
            return GateOutcome.LATER

        elif choice == "approve":
            try:
                comment = _optional_comment(ctx, "Comment (optional, Enter to skip):")
            except KeyboardInterrupt:
                continue
            if _record(ctx, workflow_id, "approve", comment):
                ctx.console.print(f"{ctx.glyphs.ok} Approved by {actor}.", style="ok", markup=False)
                return GateOutcome.APPROVED
            redraw = False

        elif choice == "reject":
            try:
                comment = _optional_comment(ctx, "Comment (optional, Enter to skip):")
                if not ctx.prompter.confirm("Reject this product? The workflow ends here."):
                    continue
            except KeyboardInterrupt:
                continue
            if _record(ctx, workflow_id, "reject", comment):
                ctx.console.print(
                    f"{ctx.glyphs.failed} Rejected by {actor}.", style="warn", markup=False
                )
                return GateOutcome.REJECTED
            redraw = False

        elif choice == "revise":
            revision = _required_comment(ctx, workflow_id, "request_revision")
            if revision is None:
                continue
            if _record(ctx, workflow_id, "request_revision", revision):
                ctx.console.print(
                    f"{ctx.glyphs.ok} Revision requested by {actor}.", style="ok", markup=False
                )
                return GateOutcome.REVISION_REQUESTED
            redraw = False

        elif choice == "cancel":
            try:
                comment = _optional_comment(ctx, "Comment (optional, Enter to skip):")
                if not ctx.prompter.confirm("Cancel this workflow? It cannot be resumed."):
                    continue
            except KeyboardInterrupt:
                continue
            if _record(ctx, workflow_id, "cancel", comment):
                ctx.console.print(
                    f"{ctx.glyphs.failed} Cancelled by {actor}.", style="warn", markup=False
                )
                return GateOutcome.CANCELLED
            redraw = False


# ----- the optional design gate ---------------------------------------------------------------


DESIGN_OPTIONS = [
    Option("approve", "Approve", "continue to implementation"),
    Option("revise", "Request revision", "send it back to the Design agent with your comment"),
    Option("reject", "Reject", "end the workflow"),
    Option("json", "View raw JSON"),
    Option("markdown", "View as markdown"),
    Option("later", "Decide later", "back to the menu; resume it any time"),
]


def design_gate(ctx: CliContext, workflow_id: uuid.UUID) -> GateOutcome:
    """Show the whole design and let the person decide. Loops until a decision or "decide later".

    Only reached when the person turned the design gate on (main menu). Approving records the
    decision; the driver then runs the deterministic readiness check that moves the workflow on.
    Rejecting ends the workflow; a revision sends the design back with the person's comment.
    """
    actor = ctx.actor.actor_id
    redraw = True  # a clean screen for the design; not after a message the person must still read
    extra: RenderableType | None = None  # a view (raw JSON, markdown) kept below the design
    while True:
        with ctx.session() as db:
            view = load_design(db, workflow_id)
        if redraw:
            workflow_screen(ctx, workflow_id, WorkflowState.DESIGN_COMPLETE)
            ctx.console.print(
                render_design_card(
                    view.design,
                    view.story,
                    ctx.glyphs,
                    view.version,
                    run=view.run,
                    revision_comments=view.revision_comments,
                    attachments=view.attachments,
                )
            )
            if extra is not None:
                ctx.console.print(extra)
        extra, redraw = None, True
        try:
            choice = ctx.prompter.select(
                "Your decision on the design", DESIGN_OPTIONS, default=len(DESIGN_OPTIONS) - 1
            )
        except KeyboardInterrupt:
            return GateOutcome.LATER  # Ctrl+C at the menu decides nothing
        if choice.startswith("/"):
            run_command(ctx, choice)
            redraw = False  # its output stays above the menu
            continue

        if choice == "json":
            extra = Syntax(design_json(view.design), "json", word_wrap=True)
        elif choice == "markdown":
            extra = Markdown(render_design_markdown(view.design, view.story, view.version))
        elif choice == "later":
            return GateOutcome.LATER

        elif choice == "approve":
            try:
                comment = _optional_comment(ctx, "Comment (optional, Enter to skip):")
            except KeyboardInterrupt:
                continue
            if _record(ctx, workflow_id, "approve", comment, "design"):
                ctx.console.print(
                    f"{ctx.glyphs.ok} Design approved by {actor}.", style="ok", markup=False
                )
                return GateOutcome.APPROVED
            redraw = False

        elif choice == "revise":
            revision = _required_comment(ctx, workflow_id, "request_revision", "design")
            if revision is None:
                continue
            if _record(ctx, workflow_id, "request_revision", revision, "design"):
                ctx.console.print(
                    f"{ctx.glyphs.ok} Design revision requested by {actor}.",
                    style="ok",
                    markup=False,
                )
                return GateOutcome.REVISION_REQUESTED
            redraw = False

        elif choice == "reject":
            try:
                comment = _optional_comment(ctx, "Comment (optional, Enter to skip):")
                if not ctx.prompter.confirm("Reject this design? The workflow ends here."):
                    continue
            except KeyboardInterrupt:
                continue
            if _record(ctx, workflow_id, "reject", comment, "design"):
                ctx.console.print(
                    f"{ctx.glyphs.failed} Design rejected by {actor}.", style="warn", markup=False
                )
                return GateOutcome.REJECTED
            redraw = False


# ----- escalation: a workflow handed to a human -----------------------------------------------


class EscalationOutcome(enum.StrEnum):
    GRANTED = "granted"  # more engineering runs were granted; the loop goes on
    CANCELLED = "cancelled"
    MARKED_FAILED = "marked_failed"
    LATER = "later"  # nothing was decided; the workflow waits


ESCALATION_OPTIONS = [
    Option("grant", "Grant additional iterations", "allow more engineering runs; the loop goes on"),
    Option("cancel", "Cancel workflow", "stop it for good"),
    Option("fail", "Mark as failed", "end it as failed"),
    Option("later", "Decide later", "back to the menu; resume it any time"),
]


def _apply_resolution(
    service: WorkflowService,
    workflow_id: uuid.UUID,
    decision: InterventionDecision,
    actor: str,
    comment: str | None,
    additional: int | None,
    engine: PolicyEngine,
) -> None:
    """The one place a human's intervention resolution reaches the service (human actor only)."""
    service.resolve_intervention(
        workflow_id,
        decision=decision,
        resolved_by=actor,
        comment=comment,
        additional_iterations=additional,
        policy=engine,
    )


def _record_resolution(
    ctx: CliContext,
    workflow_id: uuid.UUID,
    decision: InterventionDecision,
    comment: str | None,
    additional: int | None = None,
) -> bool:
    """Record the resolution as the API route does (commit on success). False, with the reason
    printed, when the service refuses it (for example a grant outside the allowed range)."""
    engine = ctx.policy_factory()
    try:
        with ctx.session() as db:
            service = WorkflowService(db)
            _apply_resolution(
                service, workflow_id, decision, ctx.actor.actor_id, comment, additional, engine
            )
            service.commit()
    except (InterventionNotAllowedError, InvalidInterventionError) as exc:
        ctx.console.print(f"Refused: {exc}", style="err", markup=False)
        return False
    return True


def _ask_extra_iterations(ctx: CliContext) -> int | None:
    """How many extra engineering runs to grant (typed; Enter takes the stated default; None when
    the person backs out)."""
    ceiling = ctx.policy_factory().review_loop().max_granted_iterations
    while True:
        try:
            answer = ctx.prompter.text(
                f"How many extra engineering runs (1-{ceiling}, Enter for "
                f"{DEFAULT_GRANTED_ITERATIONS})?",
                commands=False,
            ).strip()
        except KeyboardInterrupt:
            return None
        if not answer:
            return min(DEFAULT_GRANTED_ITERATIONS, ceiling)
        if answer.isdigit() and 1 <= int(answer) <= ceiling:
            return int(answer)
        ctx.console.print(f"Enter a whole number from 1 to {ceiling}.", style="err", markup=False)


def escalation_gate(ctx: CliContext, workflow_id: uuid.UUID) -> EscalationOutcome:
    """Show the escalation report and let the person resolve it (human decisions only)."""
    actor = ctx.actor.actor_id
    redraw = True  # a clean screen for the report; not after a message the person must still read
    while True:
        if redraw:
            with ctx.session() as db:
                detail = WorkflowService(db).get_workflow(workflow_id, policy=ctx.policy_factory())
                report = detail.escalation_report.content if detail.escalation_report else None
            workflow_screen(ctx, workflow_id, WorkflowState.HUMAN_INTERVENTION_REQUIRED)
            if report is not None:
                ctx.console.print(render_escalation(report, ctx.glyphs))
            else:
                ctx.console.print("No escalation report is stored for this workflow.", style="warn")
        redraw = True
        try:
            choice = ctx.prompter.select("Your decision", ESCALATION_OPTIONS, default=3)
        except KeyboardInterrupt:
            return EscalationOutcome.LATER
        if choice.startswith("/"):
            run_command(ctx, choice)
            redraw = False  # its output stays above the menu
            continue

        if choice == "later":
            return EscalationOutcome.LATER

        elif choice == "grant":
            extra = _ask_extra_iterations(ctx)
            if extra is None:
                continue
            try:
                comment = _optional_comment(ctx, "Comment (optional, Enter to skip):")
            except KeyboardInterrupt:
                continue
            if _record_resolution(
                ctx, workflow_id, InterventionDecision.GRANT_ADDITIONAL_ITERATIONS, comment, extra
            ):
                ctx.console.print(
                    f"{ctx.glyphs.ok} {extra} extra engineering run(s) granted by {actor}.",
                    style="ok",
                    markup=False,
                )
                return EscalationOutcome.GRANTED
            redraw = False

        elif choice == "cancel":
            try:
                comment = _optional_comment(ctx, "Comment (optional, Enter to skip):")
                if not ctx.prompter.confirm("Cancel this workflow? It cannot be resumed."):
                    continue
            except KeyboardInterrupt:
                continue
            if _record_resolution(ctx, workflow_id, InterventionDecision.CANCEL, comment):
                ctx.console.print(
                    f"{ctx.glyphs.failed} Cancelled by {actor}.", style="warn", markup=False
                )
                return EscalationOutcome.CANCELLED
            redraw = False

        elif choice == "fail":
            try:
                comment = _optional_comment(ctx, "Comment (optional, Enter to skip):")
                if not ctx.prompter.confirm("Mark this workflow as failed?"):
                    continue
            except KeyboardInterrupt:
                continue
            if _record_resolution(ctx, workflow_id, InterventionDecision.MARK_FAILED, comment):
                ctx.console.print(
                    f"{ctx.glyphs.failed} Marked failed by {actor}.", style="warn", markup=False
                )
                return EscalationOutcome.MARKED_FAILED
            redraw = False


# ----- resuming a failed engineering run that needs a human --------------------------------


def resume_override_gate(ctx: CliContext, refusal: str) -> ResumeOverride | None:
    """The resume was refused because the failure asked for a human. Let the person take that
    decision: resume anyway, with their name and a reason (both are recorded on the resume).

    Returns the override, or None if they decline or back out. Nothing is overridden by default,
    and end of input raises instead of answering.
    """
    ctx.console.print(
        f"The failed engineering run cannot be resumed on its own: {refusal}",
        style="warn",
        markup=False,
    )
    ctx.console.print(
        "You can resume it anyway. Your name and the reason you give are recorded on the "
        "workflow's audit trail.",
        style="muted",
        markup=False,
    )
    try:
        if not ctx.prompter.confirm("Resume this failed run anyway?"):
            return None
        while True:
            reason = ctx.prompter.text(
                "Why is it right to resume? (required)", commands=False
            ).strip()
            if reason:
                return ResumeOverride(by=ctx.actor.actor_id, reason=reason)
            ctx.console.print("A reason is required.", style="err", markup=False)
    except KeyboardInterrupt:
        return None


def dead_run_gate(ctx: CliContext, refusal: str) -> ResumeOverride | None:
    """The workflow is recorded as running, but a person may know it is not: the terminal that ran
    it was closed, or Docker or the database stopped under it. Let them say so, with their name and
    a reason (both recorded on the resume). Returns the override, or None if they decline.

    Saying so while the run is in fact still going would put two runs on one workflow, which is why
    the factory waits an hour by itself and only asks before that.
    """
    ctx.console.print(
        f"This workflow is recorded as still running: {refusal}",
        style="warn",
        markup=False,
    )
    ctx.console.print(
        "If the process that ran it is gone (the terminal was closed, or Docker or the database "
        "stopped), nothing is working on it and you can mark that run as interrupted and resume. "
        "If it may still be running, answer no: two runs would work on one workflow.",
        style="muted",
        markup=False,
    )
    try:
        if not ctx.prompter.confirm("Is the run really dead? Mark it interrupted and resume?"):
            return None
        while True:
            reason = ctx.prompter.text(
                "How do you know it is dead? (required)", commands=False
            ).strip()
            if reason:
                return ResumeOverride(by=ctx.actor.actor_id, reason=reason)
            ctx.console.print("A reason is required.", style="err", markup=False)
    except KeyboardInterrupt:
        return None


def resume_limit_gate(ctx: CliContext, budget: ResumeBudget) -> tuple[int, str] | None:
    """The workflow used all the resumes it may have. Let the person allow more for this one
    workflow: how many, and why. Returns ``(additional, reason)``, or None if they decline.

    Their name and the reason go on the workflow's audit trail; the limit never goes above the hard
    cap in code, so the number offered is what is left under it.
    """
    most = budget.raisable_by
    ctx.console.print(
        f"This workflow used {budget.resumed} of its {budget.limit} allowed resumes. You can allow "
        f"up to {most} more for this workflow only. Your name and the reason you give are "
        "recorded on its audit trail.",
        style="warn",
        markup=False,
    )
    try:
        if not ctx.prompter.confirm("Allow more resumes for this workflow?"):
            return None
        default = min(DEFAULT_GRANT, most)
        while True:
            raw = ctx.prompter.text(
                f"How many more resumes? (1-{most}, Enter for {default})", commands=False
            ).strip() or str(default)
            if raw.isdigit() and 1 <= int(raw) <= most:
                additional = int(raw)
                break
            ctx.console.print(f"Enter a number from 1 to {most}.", style="err", markup=False)
        while True:
            reason = ctx.prompter.text(
                "Why is it right to try again? (required)", commands=False
            ).strip()
            if reason:
                return additional, reason
            ctx.console.print("A reason is required.", style="err", markup=False)
    except KeyboardInterrupt:
        return None


# ----- a generated CI check list (onboarding of a repository without a hand-written one) -------


def _workflow_project(ctx: CliContext, workflow_id: uuid.UUID) -> str:
    """The GitLab project ``workflow_id`` works on (its connection, else the ``.env`` one)."""
    with ctx.session() as db:
        if ctx.targets is not None:
            return ctx.targets.target_of_workflow(db, workflow_id).project_path
    from gtaf_factory.integrations.gitlab.config import GitLabSettings

    return GitLabSettings().gitlab_target_project.strip()


def _record_ci_checks(
    ctx: CliContext,
    workflow_id: uuid.UUID,
    draft_id: uuid.UUID,
    *,
    approve: bool,
    by: str | None = None,
) -> None:
    with ctx.session() as db:
        ValidationConfigService(db).decide(
            draft_id, approve=approve, by=by or ctx.actor.actor_id, workflow_id=workflow_id
        )
        db.commit()


def ci_checks_gate(ctx: CliContext, workflow_id: uuid.UUID) -> bool:
    """Before delivery: a repository's generated CI check list must have a person's approval.

    True when CI can run (a hand-written config, or an approved draft); False when it cannot yet
    (the person chose later or rejected the draft, or there is nothing to approve).
    """
    project = _workflow_project(ctx, workflow_id)
    if not project:
        return True  # nothing configured: the delivery configuration check reports it
    with ctx.session() as db:
        configs = ValidationConfigService(db)
        if configs.has_file(project):
            return True
        latest = configs.latest(project)
        draft = configs.pending(project)
    if latest is not None and latest.status is ValidationConfigStatus.APPROVED:
        return verify_check_list_gate(ctx, workflow_id, project)
    if draft is None:
        reason = (
            "its generated check list was rejected"
            if latest is not None
            else "no check commands were found in it"
        )
        ctx.console.print(
            f"CI cannot run on {project}: {reason}. Add validation_configs/{project}.yaml "
            "(or .yml; see docs/validation-engine.md), then resume.",
            style="err",
            markup=False,
        )
        return False
    ctx.console.print(
        f"{project} has no hand-written CI check list. Onboarding drafted this one from the "
        "commands the repository declares. These commands run in the sandbox (network off) on "
        "every iteration, and the required ones block the CI gate.",
        style="warn",
        markup=False,
    )
    ctx.console.print(Syntax(draft.content, "yaml", word_wrap=True))
    if auto_setup(ctx):
        _record_ci_checks(
            ctx,
            workflow_id,
            draft.draft_id,
            approve=True,
            by=auto_actor(ctx),
        )
        ctx.console.print(
            f"{ctx.glyphs.ok} CI check list approved automatically (ENVIRONMENT_AUTO_SETUP is "
            "on; set it to false to decide it yourself).",
            style="ok",
            markup=False,
        )
        return verify_check_list_gate(ctx, workflow_id, project)
    options = [
        Option("approve", "Approve this check list", "CI uses it for this repository"),
        Option("reject", "Reject it", "write validation_configs/... by hand instead"),
        Option("later", "Decide later", "the workflow waits"),
    ]
    try:
        choice = ctx.prompter.select("Approve the CI check list?", options, default=2)
    except KeyboardInterrupt:
        return False
    if choice == "approve":
        _record_ci_checks(ctx, workflow_id, draft.draft_id, approve=True)
        ctx.console.print("CI check list approved.", style="ok", markup=False)
        return verify_check_list_gate(ctx, workflow_id, project)
    if choice == "reject":
        _record_ci_checks(ctx, workflow_id, draft.draft_id, approve=False)
        ctx.console.print(
            f"Rejected. Add validation_configs/{project}.yaml (or .yml), then resume.",
            style="muted",
            markup=False,
        )
    return False


def verify_check_list_gate(ctx: CliContext, workflow_id: uuid.UUID, project: str) -> bool:
    """Run a generated check list once in the sandbox before any agent relies on it.

    True when it ran (or was run before, or cannot be run in this session); False when a check
    cannot run in the sandbox (a missing tool, a refused download): the workflow waits with the
    reason instead of failing every engineering iteration for it later."""
    from gtaf_factory.cli.image_gate import image_gate
    from gtaf_factory.cli.ui.stream import StreamView
    from gtaf_factory.cli.wiring import build_stack_onboarding, build_stack_sandbox
    from gtaf_factory.orchestrator.environment.install_proxy import ensure_registries
    from gtaf_factory.stacks import get_registry

    with ctx.session() as db:
        configs = ValidationConfigService(db)
        row = configs.needs_verification(project)
        if row is None:
            return True
        onboarding = build_stack_onboarding(ctx, db, workflow_id)
        if onboarding is None:
            return True  # no repository access in this session: engineering will find out
        try:
            config = configs.load(project)
        except Exception:  # noqa: BLE001 - the CI step reports a bad config itself
            return True
        cli, runner, install_runner = build_stack_sandbox(ctx, db, workflow_id)
        image = config.image or get_registry().default_image()
        if image and not image_gate(ctx, image, cli):
            return False
        installs = [c.command for c in config.checks if c.network == "proxy"]
        hosts = sorted(
            {h for m in get_registry().install_matches(installs) for h in m.toolchain.registries}
        )
        if hosts:
            ensure_registries(hosts)
        view = StreamView(ctx.console, ctx.glyphs, plain=ctx.plain)
        from gtaf_factory.orchestrator.validation_configs.repair import (
            MAX_ROUNDS,
            repair_check_list,
        )

        round_number = 0
        while True:
            with view:
                view.step_started("environment", f"Running the CI check list once in {image}")
                outcome = onboarding.verify_check_list(
                    workflow_id,
                    row,
                    configs,
                    docker=cli,
                    runner=runner,
                    install_runner=install_runner,
                    on_line=lambda line: view.line("environment", line),
                )
                view.step_finished(
                    "environment", "works" if outcome.ok else "cannot run", ok=bool(outcome.ok)
                )
            db.commit()
            if outcome.ok or round_number >= MAX_ROUNDS:
                break
            # A time-out, or a check that needs a download its offline run never made, has a fix
            # that needs no judgement; the revised list is run again (bounded, then it waits).
            repair = repair_check_list(row.content, outcome.to_dict())
            if repair is None:
                break
            round_number += 1
            configs.revise(
                row.draft_id, repair.text, workflow_id=workflow_id, changes=repair.changes
            )
            db.commit()
            for change in repair.changes:
                ctx.console.print(f"Repaired the check list: {change}", style="muted", markup=False)
    style = "ok" if outcome.ok else "err"
    ctx.console.print(outcome.summary, style=style, markup=False)
    if not outcome.ok:
        ctx.console.print(
            "The workflow waits: fix the environment (or the check list in "
            f"validation_configs/{project}.yaml), then resume it.",
            style="err",
            markup=False,
        )
    return bool(outcome.ok)
