"""What the engineering run is doing, read from the audit events it commits phase by phase.

``run_engineering`` writes an audit event with ``metadata["event"]`` as each phase finishes and
commits after it, so a second database session sees the run advance. Nothing here changes
sandbox behaviour or asks the run for callbacks; it only reads.

This is the coarse view (which phase the run is in, from the database). The fine view comes from
the run itself: its steps (clone, install, tests, commit, push) and, while the coding agent works in
its sandbox container, what it does as it does it (the files it edits, the commands it runs), read
from the container's output as it is written (``SandboxSpec.on_output``,
``integrations/opencode/live.py``) and shown by ``cli/ui/delivery_view.py``.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

#: (key, label, events that complete the phase). In run order.
ENGINEERING_PHASES: tuple[tuple[str, str, frozenset[str]], ...] = (
    ("clone", "Clone and branch", frozenset({"branch_created", "branch_reused"})),
    ("setup", "Install dependencies", frozenset({"setup_done", "setup_skipped"})),
    ("baseline", "Baseline tests", frozenset({"baseline_tests"})),
    ("opencode", "OpenCode", frozenset({"harness_finished"})),
    ("post", "Post-run tests", frozenset({"post_run_tests"})),
    ("commit", "Commit", frozenset({"commit"})),
    ("push", "Push", frozenset({"push", "push_skipped"})),
)

#: The event that starts a run; later events belong to it until another one appears.
RUN_START_EVENT = "workspace_created"


@dataclass(frozen=True)
class PhaseStatus:
    key: str
    label: str
    status: str  # "done" | "running" | "pending"


def phase_statuses(events: Iterable[str], *, started: bool = True) -> list[PhaseStatus]:
    """Each phase done, running (the first not done) or pending, from the event names seen.

    ``started=False`` (no run has begun) leaves every phase pending.
    """
    seen = set(events)
    out: list[PhaseStatus] = []
    running_assigned = not started
    for key, label, completing in ENGINEERING_PHASES:
        if completing & seen:
            out.append(PhaseStatus(key, label, "done"))
        elif not running_assigned:
            out.append(PhaseStatus(key, label, "running"))
            running_assigned = True
        else:
            out.append(PhaseStatus(key, label, "pending"))
    return out


def current_run_events(named: Iterable[tuple[str, str | None]]) -> list[str]:
    """Event names of the newest run, from ``(event name, run id)`` pairs in order.

    A ``workspace_created`` starts a run; events of other runs are not mixed in.
    """
    names: list[str] = []
    run: str | None = None
    for name, run_id in named:
        if name == RUN_START_EVENT:
            names, run = [name], run_id
        elif run is None or run_id is None or run_id == run:
            names.append(name)
            run = run if run is not None else run_id
    return names
