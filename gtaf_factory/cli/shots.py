"""Before/after screenshots from the CLI: starting the background worker on first use.

The worker (``gtaf_factory.cli.local_copy_worker``) is created the first time an iteration reaches a local copy
in a session that has the feature, and stopped when the CLI exits. A failure to create it is one
line; nothing else depends on it.
"""

from __future__ import annotations

import uuid
from typing import Any

from rich.text import Text

from gtaf_factory.cli.context import CliContext


def shots_available(ctx: CliContext) -> bool:
    return ctx.shot_worker is not None or ctx.shot_worker_factory is not None


def shot_worker(ctx: CliContext) -> Any:
    """The running worker, creating it on first use; None when this session has none."""
    if ctx.shot_worker is not None:
        return ctx.shot_worker
    if ctx.shot_worker_factory is None:
        return None
    try:
        ctx.shot_worker = ctx.shot_worker_factory()
    except Exception as exc:  # noqa: BLE001 - one line; the workflow goes on
        reason = f"{type(exc).__name__}: {exc}"[:200]
        ctx.console.print(Text(f"Screenshots are not available: {reason}", style="muted"))
        ctx.shot_worker_factory = None  # do not retry (and repeat the line) on every iteration
        return None
    return ctx.shot_worker


def queue_shots(ctx: CliContext, workflow_id: uuid.UUID, iteration: int) -> bool:
    """Queue the capture of an iteration; True when it was queued. Never raises."""
    try:
        worker = shot_worker(ctx)
        if worker is None:
            return False
        worker.enqueue(workflow_id, iteration)
        if workflow_id not in ctx.shots_announced:
            ctx.shots_announced.add(workflow_id)
            ctx.console.print(
                Text(
                    "Screenshots: before/after of the changed pages are taken in the background "
                    "(shown in the review viewer).",
                    style="muted",
                )
            )
        return True
    except Exception:  # noqa: BLE001 - screenshots must never disturb a workflow
        return False


def stop_shot_worker(ctx: CliContext) -> None:
    worker, ctx.shot_worker = ctx.shot_worker, None
    if worker is not None:
        try:
            worker.stop()
        except Exception:  # noqa: BLE001 - shutting down must not fail
            pass
