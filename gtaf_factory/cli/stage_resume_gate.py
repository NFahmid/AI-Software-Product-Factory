"""The question put to a person when a workflow failed in review, PM or Design.

``gtaf_factory.orchestrator.stage_resume`` can return such a workflow to the stage that failed;
this asks whether to. Used by the driver (PM, Design: before anything else runs) and by the
delivery half (review: instead of a new engineering run).
"""

from __future__ import annotations

from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.stage_failure import STAGE_LABELS
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.orchestrator.stage_resume import StageResumePlan

RESUME, ENGINEERING, LATER = "stage", "engineering", "later"


def ask_stage_resume(
    ctx: CliContext, plan: StageResumePlan, *, offer_engineering: bool = False
) -> str:
    """``RESUME``, ``ENGINEERING`` (only when offered) or ``LATER``. Without a terminal nothing
    is decided: ``LATER``."""
    label = STAGE_LABELS.get(plan.stage, plan.stage)
    category = f" [{plan.category}]" if plan.category else ""
    ctx.console.print(
        f"The workflow failed in {label}{category}. It can run again from there; nothing before "
        "it is redone.",
        style="warn",
        markup=False,
    )
    if plan.last_error:
        ctx.console.print(f"Last error: {plan.last_error}", style="muted", markup=False)
    if not ctx.prompter.interactive:
        return LATER
    options = [Option(RESUME, f"Resume {label}", "run it again from where it stopped")]
    if offer_engineering:
        options.append(Option(ENGINEERING, "Redo engineering", "a new coding run for this round"))
    options.append(Option(LATER, "Not now", "leave the workflow as it is"))
    try:
        choice = ctx.prompter.select("What now?", options, default=0)
    except KeyboardInterrupt:
        choice = LATER
    if choice == RESUME:
        ctx.console.print(f"Resuming {label}.", style="muted", markup=False)
    elif choice == LATER:
        ctx.console.print("Not now. The workflow is unchanged.", style="muted")
    return str(choice)
