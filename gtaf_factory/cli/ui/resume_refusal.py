"""The card for a refused resume: what stopped it, why the run failed, and what to do next.

Built from a ``ResumeRefusedError`` (its message, its budget and its next-step hints); the words
about what to do are written where the rule is (``gtaf_factory.orchestrator.engineer.resume.resume_hints``), so
this only lays them out.
"""

from __future__ import annotations

import uuid

from rich.console import Group, RenderableType
from rich.text import Text

from gtaf_factory.cli.format import Glyphs
from gtaf_factory.orchestrator.engineer.resume import ResumeBudget, ResumeRefusedError

_MESSAGE_CHARS = 240


def _last_failure(budget: ResumeBudget) -> str | None:
    if not budget.last_failure:
        return None
    text = budget.last_failure
    if budget.failed_step:
        text += f" at step '{budget.failed_step}'"
    if budget.failure_message:
        first = " ".join(budget.failure_message.split())
        text += f": {first[:_MESSAGE_CHARS]}" + ("…" if len(first) > _MESSAGE_CHARS else "")
    return text


def render_resume_refusal(
    workflow_id: uuid.UUID, exc: ResumeRefusedError, g: Glyphs, *, nothing_pushed: bool = True
) -> RenderableType:
    """``✗ Cannot resume workflow <id>: <why>``, the last failure, the next steps, and a line saying
    the workflow was not touched."""
    lines: list[RenderableType] = [
        Text(f"{g.failed} Cannot resume workflow {str(workflow_id)[:8]}: {exc}.", style="err")
    ]
    last = _last_failure(exc.budget) if exc.budget is not None else None
    if last:
        lines.append(Text(f"  Last failure: {last}", style="warn"))
    if exc.hints:
        lines.append(Text("  Next:", style="key"))
        lines.extend(Text(f"    {g.dot} {hint}") for hint in exc.hints)
    lines.append(
        Text(
            "  The workflow is unchanged." + (" Nothing was pushed." if nothing_pushed else ""),
            style="muted",
        )
    )
    return Group(*lines)
