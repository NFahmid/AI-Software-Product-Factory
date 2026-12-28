"""The live screen while the delivery half runs: the tracker and what the stage is doing."""

from __future__ import annotations

import threading

from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.panel import Panel
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

from gtaf_factory.cli.format import Glyphs
from gtaf_factory.cli.phases import PhaseStatus
from gtaf_factory.cli.ui.stream import REFRESH_PER_SECOND, StreamView
from gtaf_factory.cli.ui.tracker import PipelineTracker
from gtaf_factory.cli.watcher import Snapshot

WAITING_TEXT = {
    "engineering": "OpenCode works in a sandbox container",
    "ci": "running the repository's checks in the sandbox",
    "review": "the Reviewer is reading the change",
    "mr": "opening the Draft merge request",
}


class DeliveryView:
    """Shared by the stage thread (stream events), the watcher thread (snapshots) and Rich's
    refresh thread (drawing)."""

    def __init__(
        self,
        console: Console,
        glyphs: Glyphs,
        tracker: PipelineTracker,
        stream: StreamView,
        *,
        plain: bool = False,
    ) -> None:
        self._console = console
        self._g = glyphs
        self.tracker = tracker
        self.stream = stream
        self._plain = plain
        self._lock = threading.Lock()
        self._phases: list[PhaseStatus] = []
        self._last_announced: str | None = None
        self._live: Live | None = None
        self._paused = False

    # ----- input ------------------------------------------------------------------------------

    def apply(self, snapshot: Snapshot) -> None:
        """A watcher snapshot: sync the tracker, remember the engineering phases."""
        with self._lock:
            self._phases = list(snapshot.phases)
        self.tracker.iteration = snapshot.loop_position
        self.tracker.max_iterations = snapshot.allowed
        self.tracker.sync(snapshot.state, failed_stage=snapshot.failed_stage)
        if self._plain:
            running = self.tracker.running()
            if running and running != self._last_announced:
                self._last_announced = running
                self._console.print(f"{running}: started", markup=False)

    # ----- drawing ----------------------------------------------------------------------------

    def _activity(self) -> RenderableType:
        running = self.tracker.running()
        if running == "review" and self.stream.has_output:
            return self.stream.render()
        row = Table.grid(padding=(0, 1))
        row.add_column()
        row.add_column()
        label = WAITING_TEXT.get(running or "", "working")
        row.add_row(Spinner("dots", style="accent"), Text(label, style="muted"))
        parts: list[RenderableType] = [row]
        if running in ("engineering", "ci", "review"):
            parts.extend(self.stream.delivery_lines(running))
        if running == "engineering":
            with self._lock:
                phases = list(self._phases)
            if phases:
                symbols = {
                    "done": (self._g.ok, "ok"),
                    "running": (self._g.running, "accent"),
                    "pending": (self._g.pending, "muted"),
                }
                line = Text()
                for i, phase in enumerate(phases):
                    symbol, style = symbols[phase.status]
                    line.append(("  " if i else "") + f"{symbol} {phase.label}", style=style)
                parts.append(line)
        return Group(*parts)

    def render(self) -> RenderableType:
        return Group(
            Panel(
                self.tracker.render(), title="Pipeline", title_align="left", border_style="muted"
            ),
            self._activity(),
        )

    # ----- lifecycle --------------------------------------------------------------------------

    def _new_live(self) -> Live:
        # A fresh Live every time (see StreamView._new_live): restarting one erases lines above.
        return Live(
            get_renderable=self.render,
            console=self._console,
            refresh_per_second=REFRESH_PER_SECOND,
            transient=True,
        )

    def start(self) -> None:
        if self._plain:
            return
        self._live = self._new_live()
        self._live.start()

    def stage_log(self, stage: str) -> None:
        """Keep what a stage did on screen once its live lines are gone: each step with its
        result, and for the coding agent what it did (plain mode printed the steps already)."""
        lines = self.stream.stage_log(stage, steps=not self._plain)
        if not lines:
            return
        if not self._plain:
            self._console.print(
                Text(f"{self.stream.stage_label(stage)}: what was done", style="muted")
            )
        for line, bad in lines:
            self._console.print(Text("  " + line, style="warn" if bad else "muted"))

    def stop(self) -> None:
        self._paused = False
        if self._live is not None:
            self._live.stop()
            self._live = None
        for stage in self.stream.pending_stages():  # a stage that ended without its card
            self.stage_log(stage)

    def pause(self) -> None:
        if self._live is not None:
            self._live.stop()
            self._live = None
            self._paused = True

    def resume(self) -> None:
        if self._paused:
            self._paused = False
            self._live = self._new_live()
            self._live.start()

    def __enter__(self) -> DeliveryView:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    def announce(self, renderable: RenderableType | str) -> None:
        """Print a finished stage's card above the live area."""
        if isinstance(renderable, str):
            renderable = Text(renderable)
        self._console.print(renderable)
