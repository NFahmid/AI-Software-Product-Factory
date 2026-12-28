"""The live panel for an agent stage: what the model is writing, as it writes it.

``StreamView`` is the CLI's ``ProgressSink``. It only shows what arrives: the answer text is
rendered dimmed in a scrolling window (the last lines), with the elapsed time and what has been
received. Before the answer starts it says how long it has been waiting and, for a model that
reasons first, how much reasoning has arrived, so a working model looks different from a stuck one.
It does not invent a token count (the provider reports tokens at the end; the reasoning is counted
in characters) and it does not fake a typewriter: a provider that cannot stream delivers its whole
answer at once and the view shows a spinner until then.

The sink methods are called from the stage's thread while Rich's refresh thread draws, so all
state is behind a lock and the panel is rendered from a callable.
"""

from __future__ import annotations

import textwrap
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from types import TracebackType
from typing import Any

from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.panel import Panel
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

from gtaf_factory.cli.format import Glyphs, duration
from gtaf_factory.cli.ui.text_safety import display_safe
from gtaf_factory.factory_common.progress import ProgressSink

STAGE_TITLES = {
    "pm": "PM Agent",
    "design": "Design Agent",
    "review": "Reviewer",
    "repo_profile": "Repo Profile Agent",
    "investigation": "Investigator",
}
#: What each agent is asked to do, for the "waiting for the model" line.
STAGE_TASKS = {
    "pm": "write the opportunity and the user story",
    "design": "write the design",
    "review": "review the change",
    "repo_profile": "describe the repository",
    "investigation": "describe what the code does today",
}
#: The panel title while a step that is not a model call runs.
STEP_TITLES = {
    "pm": "PM stage",
    "repo_profile": "PM stage: understanding the repository",
    "environment": "Setting up the environment",
    "investigation": "Design stage: reading the existing code",
    "engineering": "Engineering",
    "ci": "CI checks",
    "review": "Reviewer",
}
#: Heads the summary of what the coding agent did, in the log kept after the stage.
ENGINEERING_AGENT = "Coding agent:"
MAX_FILES_LISTED = 15
DEFAULT_TAIL_LINES = 12
REFRESH_PER_SECOND = 8
MAX_STEPS_SHOWN = 10
#: Output lines of the running step kept on screen (an image build, an install).
LINE_TAIL = 6
#: What the coding agent did, newest last: how many are kept, and how many the live view shows.
ACTIVITY_KEPT = 400
ACTIVITY_SHOWN = 8
#: The agent is "quiet" (probably thinking) after this many seconds without a report.
QUIET_AFTER_SECONDS = 8
#: Tags in front of an agent activity; a fixed width so the paths line up.
ACTIVITY_TAGS = {
    "edit": ("edit", "accent"),
    "write": ("write", "accent"),
    "read": ("read", "muted"),
    "search": ("find", "muted"),
    "run": ("run", "stream"),
    "note": ("note", "brand"),
}
#: Kinds that change a file (their path counts as "touched").
FILE_KINDS = frozenset({"edit", "write"})


@dataclass
class _Activity:
    """One thing the coding agent did (``AgentActivity`` as the view keeps it)."""

    kind: str
    text: str
    detail: str | None
    at: float


@dataclass
class _Step:
    """One concrete thing a stage did (or is doing): what, to what, and what came out of it."""

    stage: str
    text: str
    started: float
    finished: float | None = None
    ok: bool = True
    result: str | None = None


class StreamView(ProgressSink):
    def __init__(
        self,
        console: Console,
        glyphs: Glyphs,
        *,
        plain: bool = False,
        tail_lines: int = DEFAULT_TAIL_LINES,
        clock: Callable[[], float] = time.monotonic,
        title: str | None = None,
    ) -> None:
        self._console = console
        self._g = glyphs
        self._plain = plain
        self._tail = tail_lines
        self._clock = clock
        self._lock = threading.Lock()
        self._title = title
        self._stage = ""
        self._model: str | None = None
        self._attempt = 0
        self._max_attempts = 0
        self._parts: list[str] = []
        self._chunks = 0
        self._thinking_chars = 0
        self._attempt_started_at = clock()
        self._notes: list[str] = []
        self._steps: list[_Step] = []
        self._model_active = False
        self._log_printed = False
        self._started = clock()
        self._live: Live | None = None
        self._paused = False
        self._lines: deque[str] = deque(maxlen=LINE_TAIL)
        self._activities: deque[_Activity] = deque(maxlen=ACTIVITY_KEPT)
        self._tool_calls = 0
        self._touched: dict[str, str | None] = {}  # file -> what was done (+12 -3)
        self._usage: tuple[str, str | None] | None = None
        self._last_activity_at: float | None = None

    # ----- ProgressSink -----------------------------------------------------------------------

    def attempt_started(
        self, stage: str, attempt: int, max_attempts: int, model: str | None
    ) -> None:
        with self._lock:
            self._stage, self._model = stage, model
            self._attempt, self._max_attempts = attempt, max_attempts
            self._parts, self._chunks = [], 0  # a new attempt's answer starts afresh
            self._thinking_chars = 0
            self._attempt_started_at = self._clock()
            self._model_active = True
        if self._plain:
            self._console.print(
                f"{self._heading()}: attempt {attempt}/{max_attempts}", markup=False
            )

    def token(self, text: str) -> None:
        with self._lock:
            self._parts.append(text)
            self._chunks += 1

    def thinking(self, chars: int) -> None:
        with self._lock:
            self._thinking_chars += chars

    def attempt_failed(self, stage: str, attempt: int, max_attempts: int, reason: str) -> None:
        note = f"Attempt {attempt}/{max_attempts}: schema validation failed: {reason}"
        with self._lock:
            self._notes.append(note)
            self._model_active = False
        if self._plain:
            self._console.print(note, markup=False)

    def step_started(self, stage: str, text: str) -> None:
        with self._lock:
            self._model_active = False  # a new step began: the model call before it has ended
            self._steps.append(_Step(stage, text, self._clock()))
            self._lines.clear()
        if self._plain:
            self._console.print(
                f"{self._step_label(stage)}: {text} {self._g.ellipsis}", markup=False
            )

    def step_finished(self, stage: str, result: str | None = None, *, ok: bool = True) -> None:
        with self._lock:
            step = self._open_step()
            if step is None:
                return
            step.finished, step.ok, step.result = self._clock(), ok, result
            line = self._step_line(step)
            self._lines.clear()
        if self._plain:
            self._console.print(f"{self._step_label(stage)}: {line}", markup=False)

    def line(self, stage: str, text: str) -> None:
        cleaned = " ".join(display_safe(text).split())
        if not cleaned:
            return
        with self._lock:
            self._lines.append(cleaned)
        if self._plain:
            self._console.print(f"  {cleaned[:200]}", markup=False, highlight=False)

    def activity(self, stage: str, kind: str, text: str, detail: str | None = None) -> None:
        cleaned = " ".join(display_safe(text).split())
        note = " ".join(display_safe(detail or "").split()) or None
        if not cleaned:
            return
        with self._lock:
            now = self._clock()
            self._last_activity_at = now
            if kind == "usage":
                self._usage = (cleaned, note)
                return
            self._tool_calls += 0 if kind == "note" else 1
            if kind in FILE_KINDS:
                self._touched[cleaned] = note
            self._activities.append(_Activity(kind, cleaned, note, now))
        if self._plain:
            tag = ACTIVITY_TAGS.get(kind, (kind, "muted"))[0]
            extra = f"  {note}" if note else ""
            self._console.print(f"  {tag:<5} {cleaned[:160]}{extra}", markup=False, highlight=False)

    # ----- steps ------------------------------------------------------------------------------

    @staticmethod
    def _step_label(stage: str) -> str:
        return STEP_TITLES.get(stage, STAGE_TITLES.get(stage, stage))

    def _open_step(self) -> _Step | None:
        """The step that is running now (the last one not finished); the caller holds the lock."""
        return next((s for s in reversed(self._steps) if s.finished is None), None)

    def _step_line(self, step: _Step) -> str:
        """One finished step as a line: ``✓ what -> result (3s)``; the caller holds the lock."""
        # Results can quote the repository or the request: keep what a terminal may mis-measure
        # out of a live panel (see ``gtaf_factory.cli.ui.text_safety``).
        what = display_safe(step.text)
        if step.finished is None:
            return f"{self._g.failed} {what} {self._g.arrow} did not finish"
        mark = self._g.ok if step.ok else self._g.failed
        text = f"{mark} {what}"
        if step.result:
            text += f" {self._g.arrow} {' '.join(display_safe(step.result).split())}"
        return f"{text} ({duration(step.finished - step.started)})"

    def _step_lines(self) -> list[RenderableType]:
        """The finished steps for the panel (the last few)."""
        done = [s for s in self._steps if s.finished is not None]
        shown = done[-MAX_STEPS_SHOWN:]
        lines: list[RenderableType] = []
        if len(done) > len(shown):
            earlier = len(done) - len(shown)
            lines.append(Text(f"{earlier} earlier step(s) not shown", style="muted"))
        for step in shown:
            lines.append(Text(self._step_line(step), style="muted" if step.ok else "warn"))
        return lines

    def _print_step_log(self) -> None:
        """Keep what the stage did on screen after its live panel is gone (plain mode printed each
        step as it happened)."""
        with self._lock:
            if self._plain or not self._steps or self._log_printed:
                return
            self._log_printed = True
            lines = [self._step_line(s) for s in self._steps]
            failed = [not s.ok or s.finished is None for s in self._steps]
            label = self._step_label(self._steps[0].stage)
        self._console.print(Text(f"{label}: what was done", style="muted"))
        for line, bad in zip(lines, failed, strict=True):
            self._console.print(Text(f"  {line}", style="warn" if bad else "muted"))

    # ----- the delivery screen ----------------------------------------------------------------

    def _agent_summary(self) -> str:
        """``14 tool calls . 6 files changed . 31,200 tokens in . 2,900 out``; the caller holds
        the lock."""
        parts = [f"{self._tool_calls} tool call{'s' if self._tool_calls != 1 else ''}"]
        if self._touched:
            plural = "s" if len(self._touched) != 1 else ""
            parts.append(f"{len(self._touched)} file{plural} changed")
        if self._usage is not None:
            parts.append(self._usage[0].split(" \u00b7 ", 1)[-1])  # drop the "N model steps" part
        return f" {self._g.dot} ".join(parts)

    def _activity_rows(self, width: int) -> list[RenderableType]:
        """The agent's recent doings for the live screen; the caller holds the lock."""
        if not self._activities and self._usage is None:
            return []
        rows: list[RenderableType] = [Text(f"    {self._agent_summary()}", style="muted")]
        for entry in list(self._activities)[-ACTIVITY_SHOWN:]:
            tag, style = ACTIVITY_TAGS.get(entry.kind, (entry.kind, "muted"))
            detail = f"  {entry.detail}" if entry.detail else ""
            room = max(16, width - 14 - len(detail))
            text = (
                entry.text if len(entry.text) <= room else entry.text[: room - 1] + self._g.ellipsis
            )
            failed = bool(entry.detail and entry.detail.startswith(("failed", "exit ")))
            line = Text("    ", no_wrap=True)
            line.append(f"{tag:<5} ", style=style)
            line.append(f'"{text}"' if entry.kind == "note" else text)
            if detail:
                line.append(detail, style="warn" if failed else "muted")
            rows.append(line)
        if self._last_activity_at is not None:
            quiet = self._clock() - self._last_activity_at
            if quiet >= QUIET_AFTER_SECONDS:
                rows.append(
                    Text(
                        f"    nothing reported for {duration(quiet)}: the model is working "
                        "on its next step",
                        style="muted",
                    )
                )
        return rows

    def delivery_lines(self, stage: str) -> list[RenderableType]:
        """What the engineering, CI or review stage has done (finished steps), what it is doing
        now (the running step, the lines it printed, and for the coding agent its recent
        activity), for the live delivery screen."""
        width = max(40, self._console.width)
        with self._lock:
            done = [s for s in self._steps if s.stage == stage and s.finished is not None]
            running = next(
                (s for s in reversed(self._steps) if s.stage == stage and s.finished is None),
                None,
            )
            rows: list[RenderableType] = []
            for step in done[-MAX_STEPS_SHOWN:]:
                style = "muted" if step.ok else "warn"
                rows.append(Text("  " + self._step_line(step), style=style))
            if running is not None:
                waited = duration(self._clock() - running.started)
                what = display_safe(running.text)
                rows.append(
                    Text(f"  {self._g.running} {what} {self._g.ellipsis} {waited}", style="accent")
                )
                for text in self._lines:
                    shown = text[: max(20, width - 10)]
                    rows.append(Text("      " + shown, style="stream", no_wrap=True))
                if stage == "engineering":
                    rows.extend(self._activity_rows(width))
            return rows

    def stage_log(self, stage: str, *, steps: bool = True) -> list[tuple[str, bool]]:
        """``(line, bad)`` for every step ``stage`` took, and for the coding agent a summary of
        what it did; then forget them (the next iteration starts clean). ``steps=False`` leaves the
        steps out (plain mode printed each as it happened). Empty: nothing to say."""
        with self._lock:
            mine = [s for s in self._steps if s.stage == stage]
            self._steps = [s for s in self._steps if s.stage != stage]
            lines = [(self._step_line(s), not s.ok or s.finished is None) for s in mine if steps]
            if stage == "engineering" and (self._activities or self._usage is not None):
                lines.append((f"{ENGINEERING_AGENT} {self._agent_summary()}", False))
                for path, note in list(self._touched.items())[:MAX_FILES_LISTED]:
                    lines.append((f"  {path}" + (f"  {note}" if note else ""), False))
                if len(self._touched) > MAX_FILES_LISTED:
                    lines.append((f"  and {len(self._touched) - MAX_FILES_LISTED} more", False))
                if self._usage is not None and self._usage[1]:
                    lines.append((f"  estimated cost {self._usage[1]}", False))
            if stage == "engineering":
                self._activities.clear()
                self._touched.clear()
                self._usage, self._tool_calls, self._last_activity_at = None, 0, None
            return lines

    def stage_label(self, stage: str) -> str:
        return self._step_label(stage)

    def pending_stages(self) -> list[str]:
        """Stages that still have steps nobody has printed yet, in the order they began."""
        with self._lock:
            return list(dict.fromkeys(s.stage for s in self._steps))

    # ----- the panel --------------------------------------------------------------------------

    def _heading(self) -> str:
        if self._steps and not self._model_active:
            step = self._open_step() or self._steps[-1]
            return self._step_label(step.stage)
        name = self._title or STAGE_TITLES.get(self._stage, self._stage or "Agent")
        return f"{name} {self._g.dot} {self._model}" if self._model else name

    def _tail_text(self, width: int) -> str:
        text = "".join(self._parts)
        lines: list[str] = []
        for raw in text.splitlines() or [""]:
            lines.extend(textwrap.wrap(raw, width=max(20, width)) or [""])
        return "\n".join(lines[-self._tail :])

    def _status_text(self, waiting: bool) -> str:
        """What the model is doing now; the caller holds the lock."""
        ellipsis = self._g.ellipsis
        if not waiting:
            return f"writing {ellipsis}"
        waited = duration(self._clock() - self._attempt_started_at)
        if self._thinking_chars:
            return (
                f"thinking {ellipsis} {waited} {self._g.dot} "
                f"{self._thinking_chars:,} chars of reasoning"
            )
        task = STAGE_TASKS.get(self._stage)
        what = f" to {task}" if task else ""
        return f"waiting for the model{what}\n{waited} so far {self._g.dot} nothing received yet"

    def render(self) -> RenderableType:
        with self._lock:
            elapsed = self._clock() - self._started
            chars = sum(len(p) for p in self._parts)
            received = f"{self._chunks} chunk{'s' if self._chunks != 1 else ''}, {chars:,} chars"
            status = Table.grid(padding=(0, 1))
            status.add_column()
            status.add_column()
            waiting = not self._parts
            running = self._open_step()
            if running is not None:
                # A step that is not a model call: say exactly what it is doing, and for how long.
                waited = duration(self._clock() - running.started)
                status_text = f"{display_safe(running.text)} {self._g.ellipsis} {waited}"
            else:
                status_text = self._status_text(waiting)
            status.add_row(
                Spinner("dots", style="accent"),
                Text(status_text, style="muted"),
            )
            if running is not None and self._lines:
                width = max(20, self._console.width - 12)
                for text in self._lines:
                    status.add_row(Text(""), Text(text[:width], style="stream", no_wrap=True))
            body: list[RenderableType] = [Text(n, style="warn") for n in self._notes]
            body.extend(self._step_lines())
            if self._attempt and running is None:
                body.append(Text(f"Attempt {self._attempt}/{self._max_attempts}", style="muted"))
            body.append(status)
            if not waiting and running is None:
                width = max(20, self._console.width - 8)
                body.append(Text(self._tail_text(width), style="stream"))
            return Panel(
                Group(*body),
                title=Text(self._heading(), style="brand"),
                title_align="left",
                subtitle=Text(f"{duration(elapsed)} {self._g.dot} {received}", style="muted"),
                subtitle_align="left",
                border_style="accent",
            )

    @property
    def has_output(self) -> bool:
        """An attempt has started or text has arrived (the panel has something to show)."""
        with self._lock:
            return bool(self._parts) or bool(self._attempt)

    # ----- lifecycle --------------------------------------------------------------------------

    def _new_live(self) -> Live:
        # A fresh Live every time: a restarted Live remembers the height of its last frame and
        # erases that many lines above the cursor, which wipes what was printed while it was away.
        return Live(
            get_renderable=self.render,
            console=self._console,
            refresh_per_second=REFRESH_PER_SECOND,
            transient=True,  # the formatted card replaces the raw stream when the stage ends
        )

    def start(self) -> None:
        self._started = self._clock()
        with self._lock:
            self._steps, self._model_active, self._log_printed = [], False, False
        if self._plain:
            return
        self._live = self._new_live()
        self._live.start()

    def stop(self) -> None:
        self._paused = False
        if self._live is not None:
            self._live.stop()
            self._live = None
        elif self._plain:
            with self._lock:
                chars = sum(len(p) for p in self._parts)
            elapsed = duration(self._clock() - self._started)
            self._console.print(f"{self._heading()}: received {chars:,} chars in {elapsed}")
        self._print_step_log()  # a live panel is gone now; plain mode printed each step already

    def pause(self) -> None:
        """Take the panel off the screen (to ask a question); ``resume`` puts it back."""
        if self._live is not None:
            self._live.stop()
            self._live = None
            self._paused = True

    def resume(self) -> None:
        if self._paused:
            self._paused = False
            self._live = self._new_live()
            self._live.start()

    def __enter__(self) -> StreamView:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> Any:
        self.stop()
        return None
