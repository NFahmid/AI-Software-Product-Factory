"""Who answers the questions a workflow stops for: a person at the menu, or full automation.

The driver (``gtaf_factory.cli.driver``) and the delivery half (``gtaf_factory.cli.delivery``) never
ask a question themselves; they ask ``ctx.decider``. ``CliDecider`` (the default) puts each question
to the person exactly as before: every method calls the existing gate unchanged, so the rule in
``gtaf_factory.cli.gates`` (a decision is recorded only after a person chose it at a prompt) holds.

Full automation (``gtaf_factory.automation``) brings its own decider, which decides by policy and
writes an audit record for every decision. It lives outside the CLI package on purpose: no code
under ``gtaf_factory/cli`` decides a gate without a person (``tests/cli/test_no_auto_approval.py``).
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from gtaf_factory.cli.context import CliContext
    from gtaf_factory.cli.gates import EscalationOutcome, GateOutcome
    from gtaf_factory.cli.stack_gate import StackOutcome
    from gtaf_factory.orchestrator.ci.rerun import CiRerunPlan
    from gtaf_factory.orchestrator.engineer.resume import ResumeBudget, ResumeOverride
    from gtaf_factory.orchestrator.repo_profile.service import StackOnboardingRequired
    from gtaf_factory.orchestrator.stage_resume import StageResumePlan

#: What ``ci_rerun`` answers.
CI_ONLY, CI_ENGINEERING, CI_LATER = "ci", "engineering", "later"


class GateDecider(Protocol):
    """Every question the workflow loop can stop for. A method that cannot decide returns the
    "not now" answer of its gate (``LATER``, ``False``, ``None``); the workflow then waits."""

    #: True: a person is answering (screens may pause for them); False: nobody is.
    interactive: bool

    def product(self, ctx: CliContext, workflow_id: uuid.UUID) -> GateOutcome: ...
    def design(self, ctx: CliContext, workflow_id: uuid.UUID) -> GateOutcome: ...
    def design_gate_on(self, ctx: CliContext, workflow_id: uuid.UUID, reasons: list[str]) -> bool:
        """Whether the design waits for a decision (the setting, or ``reasons`` it is forced)."""
        ...

    def change_set(self, ctx: CliContext, workflow_id: uuid.UUID) -> GateOutcome: ...
    def escalation(self, ctx: CliContext, workflow_id: uuid.UUID) -> EscalationOutcome: ...
    def cost_cap(self, ctx: CliContext, workflow_id: uuid.UUID) -> bool: ...
    def stack(
        self, ctx: CliContext, workflow_id: uuid.UUID, required: StackOnboardingRequired
    ) -> StackOutcome: ...
    def ci_checks(self, ctx: CliContext, workflow_id: uuid.UUID) -> bool: ...
    def image(
        self, ctx: CliContext, image: str | None, cli: Any, run_ids: tuple[int, int] | None
    ) -> bool: ...
    def confirm_push(self, ctx: CliContext, workflow_id: uuid.UUID, question: str) -> bool: ...
    def stage_resume(
        self,
        ctx: CliContext,
        workflow_id: uuid.UUID,
        plan: StageResumePlan,
        *,
        offer_engineering: bool = False,
    ) -> str: ...
    def ci_rerun(self, ctx: CliContext, workflow_id: uuid.UUID, plan: CiRerunPlan) -> str: ...
    def resume_override(
        self, ctx: CliContext, workflow_id: uuid.UUID, refusal: str
    ) -> ResumeOverride | None: ...
    def dead_run(
        self, ctx: CliContext, workflow_id: uuid.UUID, refusal: str
    ) -> ResumeOverride | None: ...
    def resume_limit(
        self, ctx: CliContext, workflow_id: uuid.UUID, budget: ResumeBudget
    ) -> tuple[int, str] | None: ...
    def retry_after_pause(self, ctx: CliContext, workflow_id: uuid.UUID, label: str) -> bool: ...


class CliDecider:
    """A person decides, at the menu (the behaviour before full automation, unchanged)."""

    @property
    def interactive(self) -> bool:  # pragma: no cover - read through ctx.prompter
        return True

    def product(self, ctx: CliContext, workflow_id: uuid.UUID) -> GateOutcome:
        from gtaf_factory.cli.gates import product_gate

        return product_gate(ctx, workflow_id)

    def design(self, ctx: CliContext, workflow_id: uuid.UUID) -> GateOutcome:
        from gtaf_factory.cli.gates import design_gate

        return design_gate(ctx, workflow_id)

    def design_gate_on(self, ctx: CliContext, workflow_id: uuid.UUID, reasons: list[str]) -> bool:
        if ctx.design_approval:
            return True
        if reasons:
            ctx.console.print(
                "The design will wait for your decision: " + "; ".join(reasons) + ".",
                style="warn",
            )
        return bool(reasons)

    def change_set(self, ctx: CliContext, workflow_id: uuid.UUID) -> GateOutcome:
        from gtaf_factory.cli.change_set_gate import change_set_gate

        return change_set_gate(ctx, workflow_id)

    def escalation(self, ctx: CliContext, workflow_id: uuid.UUID) -> EscalationOutcome:
        from gtaf_factory.cli.gates import escalation_gate

        return escalation_gate(ctx, workflow_id)

    def cost_cap(self, ctx: CliContext, workflow_id: uuid.UUID) -> bool:
        from gtaf_factory.cli.cost_gate import cost_cap_gate

        return cost_cap_gate(ctx, workflow_id)

    def stack(
        self, ctx: CliContext, workflow_id: uuid.UUID, required: StackOnboardingRequired
    ) -> StackOutcome:
        from gtaf_factory.cli.stack_gate import stack_gate

        return stack_gate(ctx, workflow_id, required)

    def ci_checks(self, ctx: CliContext, workflow_id: uuid.UUID) -> bool:
        from gtaf_factory.cli.gates import ci_checks_gate

        return ci_checks_gate(ctx, workflow_id)

    def image(
        self, ctx: CliContext, image: str | None, cli: Any, run_ids: tuple[int, int] | None
    ) -> bool:
        from gtaf_factory.cli.image_gate import image_gate

        return image_gate(ctx, image, cli, run_ids)

    def confirm_push(self, ctx: CliContext, workflow_id: uuid.UUID, question: str) -> bool:
        try:
            return bool(ctx.prompter.confirm(question))
        except KeyboardInterrupt:
            return False

    def stage_resume(
        self,
        ctx: CliContext,
        workflow_id: uuid.UUID,
        plan: StageResumePlan,
        *,
        offer_engineering: bool = False,
    ) -> str:
        from gtaf_factory.cli.stage_resume_gate import ask_stage_resume

        return ask_stage_resume(ctx, plan, offer_engineering=offer_engineering)

    def ci_rerun(self, ctx: CliContext, workflow_id: uuid.UUID, plan: CiRerunPlan) -> str:
        from gtaf_factory.cli.ui.prompts import Option

        options = [
            Option(CI_ONLY, "Run only CI again", "the same commit, no new engineering run"),
            Option(CI_ENGINEERING, "Resume engineering", "redo the engineering run"),
            Option(CI_LATER, "Not now", "leave the workflow as it is"),
        ]
        try:
            return str(ctx.prompter.select("What now?", options, default=0))
        except KeyboardInterrupt:
            return CI_LATER

    def resume_override(
        self, ctx: CliContext, workflow_id: uuid.UUID, refusal: str
    ) -> ResumeOverride | None:
        from gtaf_factory.cli.gates import resume_override_gate

        return resume_override_gate(ctx, refusal)

    def dead_run(
        self, ctx: CliContext, workflow_id: uuid.UUID, refusal: str
    ) -> ResumeOverride | None:
        from gtaf_factory.cli.gates import dead_run_gate

        return dead_run_gate(ctx, refusal)

    def resume_limit(
        self, ctx: CliContext, workflow_id: uuid.UUID, budget: ResumeBudget
    ) -> tuple[int, str] | None:
        from gtaf_factory.cli.gates import resume_limit_gate

        return resume_limit_gate(ctx, budget)

    def retry_after_pause(self, ctx: CliContext, workflow_id: uuid.UUID, label: str) -> bool:
        from gtaf_factory.cli.ui.prompts import Option

        if not ctx.prompter.interactive:
            return False
        options = [
            Option("retry", "Retry now", f"run {label} again from where it stopped"),
            Option("later", "Leave it paused", "resume any time: menu → Resume"),
        ]
        try:
            choice = ctx.prompter.select(f"{label} paused. What now?", options, default=0)
        except KeyboardInterrupt:
            choice = "later"
        return choice == "retry"


__all__ = ["CI_ENGINEERING", "CI_LATER", "CI_ONLY", "CliDecider", "GateDecider"]
