"""The pipeline tracker: every stage with ✓ done / ● running / ○ pending / ✗ failed."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from rich.text import Text

from gtaf_factory.cli.format import Glyphs, duration
from gtaf_factory.database.models.workflow import WorkflowState

STAGES: tuple[tuple[str, str], ...] = (
    ("pm", "PM"),
    ("approval", "Approval"),
    ("design", "Design"),
    ("engineering", "Engineering"),
    ("ci", "CI"),
    ("review", "Review"),
    ("mr", "Draft MR"),
)
ORDER = [key for key, _ in STAGES]

DONE, RUNNING, PENDING, FAILED = "done", "running", "pending", "failed"

#: For a workflow in this state: the stage that is running (None: none is) and what is behind it.
_RUNNING_STAGE = {
    WorkflowState.NEW: "pm",
    WorkflowState.PM_RUNNING: "pm",
    WorkflowState.AWAITING_PRODUCT_APPROVAL: "approval",
    WorkflowState.APPROVED_FOR_DESIGN: "design",
    WorkflowState.DESIGN_RUNNING: "design",
    WorkflowState.DESIGN_COMPLETE: "design",
    WorkflowState.READY_FOR_IMPLEMENTATION: "engineering",
    WorkflowState.ENGINEERING_RUNNING: "engineering",
    WorkflowState.CHANGES_REQUIRED: "engineering",
    WorkflowState.CI_RUNNING: "ci",
    WorkflowState.REVIEW_RUNNING: "review",
    WorkflowState.REVIEW_PASSED: "mr",
}
_ALL_DONE = {
    WorkflowState.DRAFT_MR_CREATED,
    WorkflowState.AWAITING_HUMAN_REVIEW,
    WorkflowState.MR_MERGED,
    WorkflowState.MR_CLOSED,
}


def stage_of_state(state: WorkflowState) -> str | None:
    """The pipeline stage a workflow in ``state`` is in (None: it is in none)."""
    return _RUNNING_STAGE.get(state)


@dataclass
class _Stage:
    status: str = PENDING
    accumulated: float = 0.0  # seconds spent in earlier visits (the loop revisits stages)
    started: float | None = None


@dataclass
class PipelineTracker:
    glyphs: Glyphs
    clock: Callable[[], float] = time.monotonic
    iteration: int | None = None
    max_iterations: int | None = None
    _stages: dict[str, _Stage] = field(default_factory=lambda: {k: _Stage() for k in ORDER})
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def status(self, key: str) -> str:
        return self._stages[key].status

    def running(self) -> str | None:
        return next((k for k in ORDER if self._stages[k].status == RUNNING), None)

    def elapsed(self, key: str) -> float | None:
        stage = self._stages[key]
        if stage.status == PENDING and not stage.accumulated:
            return None
        live = (self.clock() - stage.started) if stage.started is not None else 0.0
        return stage.accumulated + live

    def mark(self, key: str, status: str) -> None:
        """Move a stage to ``status``, keeping its clock right (a leaving stage banks its time)."""
        with self._lock:
            stage = self._stages[key]
            if stage.status == status:
                return
            if stage.started is not None:
                stage.accumulated += self.clock() - stage.started
                stage.started = None
            stage.status = status
            if status == RUNNING:
                stage.started = self.clock()

    def sync(
        self, state: WorkflowState, failed: bool = False, failed_stage: str | None = None
    ) -> None:
        """Bring the stages in line with the workflow's state (the database is the truth).

        A stage before the running one is done; one after it is pending (a correction sends the
        loop back, so CI and Review become pending again). ``failed`` marks the running stage ✗.
        A FAILED workflow has no running stage: ``failed_stage`` (where its failure was recorded)
        is marked ✗, the stages before it done and the ones after it pending.
        """
        if state in _ALL_DONE:
            for key in ORDER:
                self.mark(key, DONE)
            return
        if state is WorkflowState.FAILED and failed_stage in ORDER:
            position = ORDER.index(failed_stage)
            for i, key in enumerate(ORDER):
                self.mark(key, DONE if i < position else FAILED if i == position else PENDING)
            return
        running = _RUNNING_STAGE.get(state)
        if running is None:  # FAILED, CANCELLED, HUMAN_INTERVENTION_REQUIRED, ...: keep as is
            if failed and self.running():
                self.mark(self.running(), FAILED)  # type: ignore[arg-type]
            return
        position = ORDER.index(running)
        for i, key in enumerate(ORDER):
            if i < position:
                self.mark(key, DONE)
            elif i == position:
                self.mark(key, FAILED if failed else RUNNING)
            elif self._stages[key].status != PENDING:
                self.mark(key, PENDING)

    def render(self) -> Text:
        g = self.glyphs
        symbols = {
            DONE: (g.ok, "ok"),
            RUNNING: (g.running, "accent"),
            PENDING: (g.pending, "muted"),
            FAILED: (g.failed, "err"),
        }
        text = Text()
        with self._lock:
            for i, (key, label) in enumerate(STAGES):
                symbol, style = symbols[self._stages[key].status]
                if i:
                    text.append("  ")
                text.append(f"{symbol} {label}", style=style)
                spent = self.elapsed(key)
                if spent is not None and self._stages[key].status != PENDING:
                    text.append(f" {duration(spent)}", style="muted")
            if self.iteration is not None:
                of = f"/{self.max_iterations}" if self.max_iterations else ""
                text.append(f"\nReview loop {self.iteration}{of}", style="muted")
        return text
