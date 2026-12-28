"""The live panel of the Design stage: a bounded, width-safe variant of ``StreamView``.

Only the Design run uses it (the PM Agent and the Reviewer keep ``StreamView`` as it is). Two things
made the plain view misbehave on a Design run that needed several attempts:

* Every failed attempt's reason was added to the panel in full. A reason can be long and quotes the
  repository's own data, so the panel grew taller with each attempt.
* That data can be in a script a terminal shapes differently from how Rich counts cells (Bengali,
  for one). A line then wraps in the terminal but not in Rich's arithmetic, the live view moves
  the cursor up too few lines, and the top border of the panel is left behind on every refresh:
  the same ``Design Agent`` box printed hundreds of times.

So here the panel never grows: at most the last few failure reasons, one line each, cut to the
terminal width, and the answer's tail is cut to what fits on screen. Text that a terminal may
mis-measure is shown as ``?`` while the stage runs (the formatted result replaces the panel
afterwards, and the full reasons are printed once if the stage fails: ``failure_summary``).
"""

from __future__ import annotations

from rich.console import Group, RenderableType
from rich.live import Live
from rich.panel import Panel
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

from gtaf_factory.cli.format import duration
from gtaf_factory.cli.ui.stream import REFRESH_PER_SECOND, StreamView
from gtaf_factory.cli.ui.text_safety import display_safe

MAX_NOTES_SHOWN = 2
#: Rows the panel needs besides the answer's tail and the failure notes: the borders, the
#: "Attempt n/m" line, the spinner line, the "earlier failures" line and a row to spare.
CHROME_ROWS = 6
MIN_TAIL_LINES = 2


class DesignStreamView(StreamView):
    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        #: Every failed attempt's full reason, for ``failure_summary``.
        self.failures: list[tuple[int, int, str]] = []

    def attempt_failed(self, stage: str, attempt: int, max_attempts: int, reason: str) -> None:
        with self._lock:
            self.failures.append((attempt, max_attempts, reason))
        super().attempt_failed(stage, attempt, max_attempts, reason)

    # ----- the panel --------------------------------------------------------------------------

    def _note_line(self, note: str, width: int) -> Text:
        flat = " ".join(display_safe(note).split())
        text = Text(flat, style="warn", no_wrap=True, overflow="ellipsis")
        text.truncate(width, overflow="ellipsis")
        return text

    def _tail_rows(self, shown_notes: int) -> int:
        height = getattr(self._console, "height", None) or 24
        return max(MIN_TAIL_LINES, min(self._tail, height - CHROME_ROWS - shown_notes))

    def render(self) -> RenderableType:
        with self._lock:
            width = max(20, self._console.width - 6)
            elapsed = self._clock() - self._started
            chars = sum(len(p) for p in self._parts)
            received = f"{self._chunks} chunk{'s' if self._chunks != 1 else ''}, {chars:,} chars"
            status = Table.grid(padding=(0, 1))
            status.add_column()
            status.add_column()
            waiting = not self._parts
            status.add_row(
                Spinner("dots", style="accent"),
                Text(self._status_text(waiting), style="muted"),
            )
            body: list[RenderableType] = []
            shown = self._notes[-MAX_NOTES_SHOWN:]
            earlier = len(self._notes) - len(shown)
            if earlier:
                body.append(Text(f"{earlier} earlier attempt(s) failed too", style="muted"))
            body.extend(self._note_line(n, width) for n in shown)
            if self._attempt:
                body.append(Text(f"Attempt {self._attempt}/{self._max_attempts}", style="muted"))
            body.append(status)
            if not waiting:
                rows = self._tail_rows(len(shown) + (1 if earlier else 0))
                tail = display_safe(self._tail_text(width)).splitlines()[-rows:]
                body.append(Text("\n".join(tail), style="stream", no_wrap=True, overflow="crop"))
            return Panel(
                Group(*body),
                title=Text(self._heading(), style="brand"),
                title_align="left",
                subtitle=Text(f"{duration(elapsed)} {self._g.dot} {received}", style="muted"),
                subtitle_align="left",
                border_style="accent",
            )

    def _new_live(self) -> Live:
        # ``crop``: a frame taller than the terminal is cut, never left behind on screen.
        return Live(
            get_renderable=self.render,
            console=self._console,
            refresh_per_second=REFRESH_PER_SECOND,
            transient=True,
            vertical_overflow="crop",
        )

    # ----- when the stage fails ---------------------------------------------------------------

    def failure_summary(self, limit: int = 400) -> list[str]:
        """One line per failed attempt, for printing once the live panel is gone."""
        lines = []
        for attempt, maximum, reason in self.failures:
            flat = " ".join(reason.split())
            lines.append(
                f"Attempt {attempt}/{maximum}: {flat[:limit]}{'...' if len(flat) > limit else ''}"
            )
        return lines


__all__ = ["DesignStreamView", "display_safe"]
