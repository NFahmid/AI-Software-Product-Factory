"""The stack gate: a repository needs a tech stack the sandbox does not have yet.

The profile step stops the workflow here instead of failing it (``StackOnboardingRequired``). This
gate takes the question to the person, step by step, and every step waits for them:

1. read what the repository needs and what the sandbox lacks (no model);
2. draft the sandbox files for the missing toolchains (a model; or none, when known toolchains only
   need combining) and show them: the full diff, what they widen, what the checks found;
3. on approval, write exactly those files into the factory's repository (never commit or push) and
   say what to do next: build the image (one printed command), update the remote;
4. once they built it, verify it in the sandbox. A fault of the image goes back to the model as
   feedback for a revised proposal; a repository's own failing tests do not stop anything.

Only when the stack works does the workflow go on. Choosing "later" at any step leaves everything
as it is: the same step is offered again the next time the workflow is opened.
"""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass
from typing import Any

from rich.console import Group
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from gtaf_factory.agents.stack.agent import StackAgent  # noqa: F401 - re-exported for patching in tests
from gtaf_factory.cli.auto_setup import auto_actor, auto_setup
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.image_gate import build_now, image_gate
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.cli.ui.stream import StreamView
from gtaf_factory.cli.wiring import build_stack_onboarding, build_stack_sandbox
from gtaf_factory.database.models.stack_proposal import StackProposal, StackProposalStatus
from gtaf_factory.orchestrator.environment.install_proxy import ensure_registries
from gtaf_factory.orchestrator.repo_profile.service import StackOnboardingRequired
from gtaf_factory.orchestrator.stacks.drafting import StackDraftFailed
from gtaf_factory.orchestrator.stacks.onboarding import (
    StackAssessment,
    StackOnboardingService,
    revision_for,
)
from gtaf_factory.orchestrator.stacks.service import StackProposalError, StackProposalService
from gtaf_factory.schemas.stack import StackManifest
from gtaf_factory.stacks import get_registry
from gtaf_factory.stacks.coverage import CoveragePlan
from gtaf_factory.stacks.proposal import ProposalError, next_steps_text


class StackOutcome(enum.Enum):
    READY = "ready"  # the stack works: the workflow goes on
    LATER = "later"  # the person chose to wait
    REJECTED = "rejected"
    BLOCKED = "blocked"  # it cannot be done with generated images, or no draft was acceptable
    UNAVAILABLE = "unavailable"  # this session cannot onboard a stack


#: How many times a stack that fails in the sandbox is sent back to the model without asking.
MAX_AUTO_REVISIONS = 3


@dataclass
class _AutoRounds:
    revisions: int = 0


def stack_gate(
    ctx: CliContext, workflow_id: uuid.UUID, required: StackOnboardingRequired
) -> StackOutcome:
    """Take a repository's missing stack to a person and see it through to a working sandbox."""
    ctx.console.print(
        Text(
            f"{required.project_path} needs {', '.join(required.languages)}, which the sandbox "
            "cannot build or test yet.",
            style="warn",
        )
    )
    try:
        return _run(ctx, workflow_id, required)
    except StackDraftFailed as exc:
        ctx.console.print(f"{ctx.glyphs.failed} {exc}", style="err", markup=False)
        ctx.console.print(
            "Nothing was written. Add the toolchain by hand under sandbox/toolchains/ (see "
            "docs/stack-onboarding.md), then resume the workflow.",
            style="muted",
            markup=False,
        )
        return StackOutcome.BLOCKED
    except (StackProposalError, ProposalError) as exc:
        ctx.console.print(f"{ctx.glyphs.failed} {exc}", style="err", markup=False)
        return StackOutcome.LATER
    except KeyboardInterrupt:
        return StackOutcome.LATER


def _run(
    ctx: CliContext, workflow_id: uuid.UUID, required: StackOnboardingRequired
) -> StackOutcome:
    with ctx.session() as db:
        onboarding = build_stack_onboarding(ctx, db, workflow_id)
        if onboarding is None:
            ctx.console.print(
                "This session cannot set up a new stack (no model or repository settings).",
                style="err",
                markup=False,
            )
            return StackOutcome.UNAVAILABLE
        proposals = StackProposalService(db)
        row = proposals.open_for(required.project_path)
        written = proposals.unverified(required.project_path)
        if written is not None and (row is None or row.applied_at is None):
            # The stack is already on disk (and in the registry) but never passed its check, and
            # what is waiting is a revision that was not written or nothing at all. Judge the
            # stack as it is first: it may have been corrected by hand, or by an earlier revision
            # that was written but not checked. Only a stack that fails is revised.
            outcome, row = _adopt(ctx, workflow_id, db, onboarding, proposals, written, row)
            db.commit()
            if outcome is not None:
                return outcome
            return _loop(ctx, workflow_id, db, onboarding, proposals, row)
        if row is None:
            with ctx.console.status("Reading the repository's stack...", spinner="dots"):
                assessment = onboarding.assess(workflow_id)
            _print_assessment(ctx, assessment)
            plan = assessment.plan
            if plan.status == "covered":
                return _covered(ctx, workflow_id, db, plan, required)
            if plan.status == "blocked":
                for note in plan.notes:
                    ctx.console.print(f"{ctx.glyphs.failed} {note}", style="err", markup=False)
                return StackOutcome.BLOCKED
            row = _prepare(ctx, workflow_id, onboarding, assessment)
            db.commit()
        return _loop(ctx, workflow_id, db, onboarding, proposals, row)


def _adopt(
    ctx: CliContext,
    workflow_id: uuid.UUID,
    db: Any,
    onboarding: StackOnboardingService,
    proposals: StackProposalService,
    written: StackProposal,
    pending: StackProposal | None,
) -> tuple[StackOutcome | None, StackProposal]:
    """Build and verify the stack that is on disk, as it is, before drafting anything again.

    ``pending`` is a revision waiting to be written over it, if there is one; it is retired
    either way (if the stack passes there is nothing to revise, and if it fails the revision is
    drafted again from this run's evidence).
    """
    ctx.console.print(
        f"{ctx.glyphs.arrow} The sandbox files for {written.bundle_id} are already written but "
        "have not passed their check: checking them as they are.",
        style="muted",
        markup=False,
    )
    if pending is not None:
        proposals.supersede(pending, "the stack on disk is checked as it is first")
    outcome, row = _run_build_and_verify(ctx, workflow_id, db, onboarding, written, build=True)
    return outcome, row


def _covered(
    ctx: CliContext,
    workflow_id: uuid.UUID,
    db: Any,
    plan: CoveragePlan,
    required: StackOnboardingRequired,
) -> StackOutcome:
    """The registry has the toolchains: make sure the profile step will agree, and that the image
    exists (built now, after asking, when the stack has an image of its own)."""
    # The profile step asks the registry which languages it can build and test. A stack that is
    # covered but names a language no toolchain declares would be sent straight back here, so say
    # so instead of claiming everything is fine.
    known = get_registry().languages()
    unknown = [language for language in required.languages if language not in known]
    if unknown:
        ctx.console.print(
            f"{ctx.glyphs.failed} The sandbox has tools for this stack, but no toolchain lists "
            f"{', '.join(unknown)} as a language it supports. Add it to the `languages` of the "
            "right file under sandbox/toolchains/ (see docs/stack-onboarding.md), then resume the "
            "workflow.",
            style="err",
            markup=False,
        )
        return StackOutcome.BLOCKED
    bundle = plan.bundle
    if bundle is not None and not bundle.builtin:
        cli, _runner, _install_runner = build_stack_sandbox(ctx, db, workflow_id)
        if not image_gate(ctx, bundle.image, cli):
            return StackOutcome.LATER
    ctx.console.print("The sandbox has everything it needs.", style="ok", markup=False)
    return StackOutcome.READY


def _prepare(
    ctx: CliContext,
    workflow_id: uuid.UUID,
    onboarding: StackOnboardingService,
    assessment: StackAssessment,
    *,
    revision: Any = None,
) -> StackProposal:
    what = "Revising" if revision is not None else "Drafting"
    if assessment.plan.missing:
        message = f"{what} the sandbox files for {', '.join(assessment.plan.missing)}..."
    else:
        message = "Combining the known toolchains into one image..."
    with ctx.console.status(message, spinner="dots"):
        return onboarding.prepare(workflow_id, assessment, revision=revision)


def _print_assessment(ctx: CliContext, assessment: StackAssessment) -> None:
    table = Table(title="What the repository needs", title_justify="left", expand=False)
    for column in ("Where", "Role", "Language", "Toolchain", "In the sandbox"):
        table.add_column(column, overflow="fold")
    registry = assessment.registry
    for c in assessment.manifest.components:
        has = c.toolchain in registry.toolchains
        table.add_row(
            c.path,
            c.role,
            c.language,
            c.toolchain,
            Text("yes", style="ok") if has else Text("missing", style="err"),
        )
    ctx.console.print(table)
    for note in assessment.plan.notes:
        if assessment.plan.status != "blocked":
            ctx.console.print(note, style="warn", markup=False)


def _loop(
    ctx: CliContext,
    workflow_id: uuid.UUID,
    db: Any,
    onboarding: StackOnboardingService,
    proposals: StackProposalService,
    row: StackProposal,
) -> StackOutcome:
    rounds = _AutoRounds()
    while True:
        status = row.status
        if status is StackProposalStatus.VERIFIED:
            return StackOutcome.READY
        if status is StackProposalStatus.REJECTED:
            return StackOutcome.REJECTED
        if status is StackProposalStatus.DRAFT:
            outcome = _decide(ctx, workflow_id, proposals, row)
            db.commit()
            if outcome is not None:
                return outcome
        elif status is StackProposalStatus.APPROVED:
            try:
                _apply(ctx, workflow_id, proposals, row)
            except StackProposalError:
                # ``apply`` marked the proposal failed; keep that, or the next resume finds it
                # approved again and fails the same way, forever.
                db.commit()
                raise
            db.commit()
        elif status is StackProposalStatus.FAILED and row.applied_at is None:
            ctx.console.print(row.error_message or "The files could not be written.", style="err")
            return StackOutcome.BLOCKED
        else:  # APPLIED, or a written proposal whose verification failed
            outcome, row = _build_and_verify(
                ctx, workflow_id, db, onboarding, proposals, row, rounds
            )
            db.commit()
            if outcome is not None:
                return outcome


def _show_proposal(ctx: CliContext, row: StackProposal) -> None:
    g = ctx.glyphs
    summary = row.summary or {}
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="muted", no_wrap=True)
    grid.add_column(overflow="fold")
    grid.add_row("Stack", ", ".join(row.needed) or "(none)")
    grid.add_row("New image", f"{row.image}  (bundle {row.bundle_id})")
    grid.add_row("Adds toolchains", ", ".join(row.added) or "none: it only combines known ones")
    grid.add_row("Languages", ", ".join(summary.get("languages", [])) or "-")
    grid.add_row("Lets checks run", ", ".join(summary.get("executables", [])) or "-")
    grid.add_row("Needs registries", ", ".join(summary.get("registries", [])) or "-")
    if row.usage:
        cost = row.usage.get("estimated_cost_usd")
        grid.add_row(
            "Drafted by",
            f"{row.usage.get('model')} in {row.attempts} attempt(s)"
            + (f", ${cost:.4f}" if cost is not None else ""),
        )
    parts: list[Any] = [grid]
    if row.findings:
        parts.append(Text("\nFor your review", style="key"))
        parts.extend(Text(f"{g.arrow} {finding}", style="warn") for finding in row.findings)
    if row.refusals:
        parts.append(
            Text(
                f"\nThe model's earlier attempts were refused {len(row.refusals)} time(s).",
                style="muted",
            )
        )
    ctx.console.print(
        Panel(
            Group(*parts),
            title=Text("New tech stack: proposed sandbox files", style="brand"),
            title_align="left",
            border_style="accent",
        )
    )
    ctx.console.print(Syntax(row.diff or "(no changes)", "diff", word_wrap=True))


def _decide(
    ctx: CliContext, workflow_id: uuid.UUID, proposals: StackProposalService, row: StackProposal
) -> StackOutcome | None:
    _show_proposal(ctx, row)
    if auto_setup(ctx):
        # The draft already passed every safety rule (pinned official images, no downloads without
        # a checksum, no privileges); ENVIRONMENT_AUTO_SETUP approves what is left to a person.
        proposals.decide(row.proposal_id, approve=True, by=auto_actor(ctx), workflow_id=workflow_id)
        ctx.console.print(
            f"{ctx.glyphs.ok} Approved automatically (ENVIRONMENT_AUTO_SETUP): writing the "
            "sandbox files.",
            style="ok",
            markup=False,
        )
        return None
    options = [
        Option(
            "approve",
            "Approve: write these files",
            "into this repository's sandbox/ folder; nothing is committed or pushed",
        ),
        Option("reject", "Reject", "nothing is written"),
        Option("later", "Decide later", "the workflow waits"),
    ]
    try:
        choice = ctx.prompter.select("Write these sandbox files?", options, default=2)
    except KeyboardInterrupt:
        return StackOutcome.LATER
    if choice == "approve":
        proposals.decide(
            row.proposal_id, approve=True, by=ctx.actor.actor_id, workflow_id=workflow_id
        )
        return None
    if choice == "reject":
        proposals.decide(
            row.proposal_id, approve=False, by=ctx.actor.actor_id, workflow_id=workflow_id
        )
        ctx.console.print("Rejected. Nothing was written.", style="muted", markup=False)
        return StackOutcome.REJECTED
    return StackOutcome.LATER


def _reload(ctx: CliContext) -> None:
    """The registry was reloaded by the write; the policy engine (executables) is rebuilt too."""
    clear = getattr(ctx.policy_factory, "cache_clear", None)
    if callable(clear):
        clear()


def _apply(
    ctx: CliContext, workflow_id: uuid.UUID, proposals: StackProposalService, row: StackProposal
) -> None:
    changes = proposals.apply(row.proposal_id, workflow_id=workflow_id)
    _reload(ctx)
    registry = get_registry()
    bundle = registry.bundles[row.bundle_id]
    hosts = list((row.summary or {}).get("registries", []))
    if auto_setup(ctx):
        # The build, the proxy and the verification follow on their own; only pushing is left.
        written = ", ".join(sorted(c.path for c in changes if c.status != "unchanged"))
        written = written or "nothing new"
        ctx.console.print(
            f"{ctx.glyphs.ok} Wrote the sandbox files for {bundle.id}: {written}. The image is "
            "built and checked next. Push these files (sandbox/) when you want others to have the "
            "same sandbox; the factory does not commit them.",
            style="ok",
            markup=False,
        )
        return
    ctx.console.print(next_steps_text(bundle, changes, hosts), markup=False)


def _build_and_verify(
    ctx: CliContext,
    workflow_id: uuid.UUID,
    db: Any,
    onboarding: StackOnboardingService,
    proposals: StackProposalService,
    row: StackProposal,
    rounds: _AutoRounds | None = None,
) -> tuple[StackOutcome | None, StackProposal]:
    failed = row.status is StackProposalStatus.FAILED
    if auto_setup(ctx):
        rounds = rounds or _AutoRounds()
        if failed:
            if rounds.revisions >= MAX_AUTO_REVISIONS:
                ctx.console.print(
                    f"{ctx.glyphs.failed} The stack still fails in the sandbox after "
                    f"{rounds.revisions} automatic revision(s). The workflow waits; resume it to "
                    "try again, or fix the toolchain under sandbox/toolchains/ by hand.",
                    style="err",
                    markup=False,
                )
                return StackOutcome.BLOCKED, row
            rounds.revisions += 1
            ctx.console.print(
                f"Revising the stack automatically ({rounds.revisions}/{MAX_AUTO_REVISIONS}): "
                "the failure goes back to the model.",
                style="warn",
                markup=False,
            )
            return None, _revise(ctx, workflow_id, db, onboarding, proposals, row)
        return _run_build_and_verify(ctx, workflow_id, db, onboarding, row, build=True)
    options = [
        Option("build", "Build it now", f"docker build {row.image} here, then verify"),
        Option("verify", "Verify now", f"the image {row.image} is already built"),
    ]
    if failed:
        options.append(
            Option("revise", "Revise the proposal", "send the failure back to the model")
        )
    options.append(Option("later", "Later", "the workflow waits; this step is offered again"))
    try:
        choice = ctx.prompter.select(
            "The image fails verification" if failed else "Has the image been built?",
            options,
            default=0,
        )
    except KeyboardInterrupt:
        return StackOutcome.LATER, row
    if choice == "later":
        return StackOutcome.LATER, row
    if choice == "revise":
        return None, _revise(ctx, workflow_id, db, onboarding, proposals, row)
    return _run_build_and_verify(ctx, workflow_id, db, onboarding, row, build=choice == "build")


def _run_build_and_verify(
    ctx: CliContext,
    workflow_id: uuid.UUID,
    db: Any,
    onboarding: StackOnboardingService,
    row: StackProposal,
    *,
    build: bool,
) -> tuple[StackOutcome | None, StackProposal]:
    """Build the image when it is missing, open the install proxy to the stack's registries, and
    run the stack in the sandbox, showing each check as it finishes."""
    cli, runner, install_runner = build_stack_sandbox(ctx, db, workflow_id)
    if build and not build_now(ctx, row.image, cli):
        if auto_setup(ctx):
            return StackOutcome.BLOCKED, row
        return None, row  # the same step is offered again
    hosts = list((row.summary or {}).get("registries", []))
    if hosts:
        with ctx.console.status("Opening the install proxy to the stack's registries..."):
            update = ensure_registries(hosts)
        if update.changed:
            ctx.console.print(
                f"{ctx.glyphs.ok} The install proxy now also allows {', '.join(update.added)}.",
                style="ok",
                markup=False,
            )
        elif not update.ok:
            ctx.console.print(f"{ctx.glyphs.failed} {update.problem}", style="warn", markup=False)
    view = StreamView(ctx.console, ctx.glyphs, plain=ctx.plain)
    with view:
        view.step_started("environment", f"Running the stack in the sandbox image {row.image}")
        outcome = onboarding.verify(
            workflow_id,
            row,
            docker=cli,
            runner=runner,
            install_runner=install_runner,
            on_line=lambda line: view.line("environment", line),
        )
        view.step_finished("environment", "works" if outcome.ok else "fails", ok=bool(outcome.ok))
    _print_verification(ctx, outcome)
    if outcome.ok:
        ctx.console.print(
            "The stack works. Continuing the workflow. Remember to push the sandbox files or open "
            "a PR/MR so the remote has them too.",
            style="ok",
            markup=False,
        )
        return StackOutcome.READY, row
    return None, row


def _print_verification(ctx: CliContext, outcome: Any) -> None:
    g = ctx.glyphs
    table = Table(title=f"Verification of {outcome.image}", title_justify="left", expand=False)
    for column in ("", "Check", "Command", "Result"):
        table.add_column(column, overflow="fold")
    for check in outcome.checks:
        table.add_row(
            Text(g.ok, style="ok") if check.ok else Text(g.failed, style="err"),
            check.name,
            check.command,
            check.outcome,
        )
    ctx.console.print(table)
    ctx.console.print(outcome.summary, style="ok" if outcome.ok else "err", markup=False)


def _revise(
    ctx: CliContext,
    workflow_id: uuid.UUID,
    db: Any,
    onboarding: StackOnboardingService,
    proposals: StackProposalService,
    failed: StackProposal,
) -> StackProposal:
    manifest = StackManifest.model_validate(failed.manifest)
    plan = CoveragePlan(
        "draft",
        tuple(failed.needed),
        missing=tuple(failed.added),
        new_bundle_id=failed.bundle_id,
        new_image=failed.image,
    )
    assessment = StackAssessment(failed.project_path, "", manifest, plan, get_registry())
    earlier = [
        row
        for row in proposals.failed_attempts(failed.project_path)
        if row.proposal_id != failed.proposal_id
    ]
    return _prepare(
        ctx, workflow_id, onboarding, assessment, revision=revision_for(failed, earlier)
    )


__all__ = ["StackOutcome", "stack_gate"]
