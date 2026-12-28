"""The cost-cap prompt: a workflow that spent its cap goes on only if a person adds money.

``orchestrator.costs.cap`` pauses the workflow (or stops its engineering run) once it has spent
``WORKFLOW_COST_CAP_USD`` plus what people granted. Before the driver runs a delivery step it calls
``cost_cap_gate``: under the cap nothing is asked; at the cap the person sees what was spent and
may add an amount (recorded as a ``COST_GRANT`` approval) or stop here. Auto-setup never grants.
"""

from __future__ import annotations

import uuid

from gtaf_factory.cli.context import CliContext
from gtaf_factory.orchestrator.costs import cap as cost_cap

DEFAULT_GRANT_USD = 5.0


def cost_cap_gate(ctx: CliContext, workflow_id: uuid.UUID) -> bool:
    """True: the workflow may spend more (under its cap, or the person just added money)."""
    with ctx.session() as db:
        current = cost_cap.status(db, workflow_id)
    if not current.reached:
        return True
    ctx.console.print(
        f"This workflow has spent ${current.spent_usd:.2f} of its ${current.cap_usd:.2f} cost cap "
        "(WORKFLOW_COST_CAP_USD plus earlier grants). It continues only if you add more.",
        style="warn",
        markup=False,
    )
    while True:
        try:
            answer = ctx.prompter.text(
                f"Add how many dollars? (1-{cost_cap.MAX_GRANT_USD:.0f}; Enter to stop here)",
                commands=False,
            ).strip()
        except KeyboardInterrupt:
            return False
        if not answer:
            return False
        try:
            amount = float(answer.lstrip("$"))
            with ctx.session() as db:
                cost_cap.grant(db, workflow_id, amount_usd=amount, granted_by=ctx.actor.actor_id)
                db.commit()
        except ValueError as exc:
            ctx.console.print(f"Not a valid amount: {exc}", style="err", markup=False)
            continue
        ctx.console.print(
            f"{ctx.glyphs.ok} Added ${amount:.2f} to the cap ({ctx.actor.actor_id}).",
            style="ok",
            markup=False,
        )
        return True


__all__ = ["DEFAULT_GRANT_USD", "cost_cap_gate"]
