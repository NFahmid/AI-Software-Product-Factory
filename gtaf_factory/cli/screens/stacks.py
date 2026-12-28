"""``/stacks`` and the Tech Stacks screen: sandbox toolchains and onboarding proposals."""

from __future__ import annotations

from rich.text import Text

from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.ui.screen import begin_screen, wait_back
from gtaf_factory.cli.ui.theme import minimal_table
from gtaf_factory.orchestrator.stacks.service import StackProposalService
from gtaf_factory.stacks import get_registry

STATUS_STYLES = {
    "VERIFIED": "ok",
    "APPLIED": "warn",
    "APPROVED": "warn",
    "DRAFT": "warn",
    "REJECTED": "muted",
    "FAILED": "err",
}


def show_stacks(ctx: CliContext) -> None:
    registry = get_registry()
    table = minimal_table(title="Tech stacks the sandbox supports", expand=False)
    for column in ("Toolchain", "Languages", "Image", "How"):
        table.add_column(column, overflow="fold")
    for name in sorted(registry.toolchains):
        spec = registry.toolchains[name]
        bundle = registry.bundle_for(name)
        how = (
            "built into the default image"
            if spec.builtin
            else ("generated" if bundle and bundle.source == "rendered" else "maintained by hand")
        )
        table.add_row(name, ", ".join(spec.languages), bundle.image if bundle else "-", how)
    ctx.console.print(table)
    with ctx.session() as db:
        rows = StackProposalService(db).recent(10)
    if not rows:
        ctx.console.print(
            "No new stack was ever proposed. When a repository needs one the sandbox lacks, the "
            "workflow stops and offers to set it up.",
            style="muted",
            markup=False,
        )
        return
    proposals = minimal_table(title="Proposals to add a stack", expand=False)
    for column in ("When", "Repository", "Adds", "Image", "Status"):
        proposals.add_column(column, overflow="fold")
    for row in rows:
        proposals.add_row(
            row.created_at.strftime("%Y-%m-%d %H:%M"),
            row.project_path,
            ", ".join(row.added) or "(combines known ones)",
            row.image,
            Text(row.status.value, style=STATUS_STYLES.get(row.status.value, "")),
        )
    ctx.console.print(proposals)


def stacks_screen(ctx: CliContext) -> None:
    """Full-screen Tech Stacks & Proposals view."""
    begin_screen(ctx, "Workspace & stacks", "Tech stacks")
    show_stacks(ctx)
    wait_back(ctx, "Back")
