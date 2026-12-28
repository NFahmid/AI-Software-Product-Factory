"""The Design stage's live panel stays small and width-safe, however many attempts fail."""

from __future__ import annotations

import io

from rich.console import Console

from gtaf_factory.cli.format import UNICODE_GLYPHS
from gtaf_factory.cli.ui.design_stream import DesignStreamView, display_safe
from gtaf_factory.cli.ui.theme import THEME

BENGALI = "Aisha bint Abu Bakr (RA), (১) আবূ সালামাহর কাছে আয়িশা (রা)"
REASON = (
    "test_scenarios [invalid_reference] No scenario uses a real value of fld:Event.title; "
    f"the repository's data holds '{BENGALI}' " + "and more " * 30
)


def _view(width: int = 80, height: int = 20) -> tuple[DesignStreamView, Console]:
    console = Console(
        file=io.StringIO(), width=width, height=height, force_terminal=True, theme=THEME
    )
    return DesignStreamView(console, UNICODE_GLYPHS, title=None), console


def _lines(console: Console, view: DesignStreamView) -> list[str]:
    console.file = io.StringIO()  # type: ignore[assignment]
    with console.capture() as capture:
        console.print(view.render())
    return capture.get().splitlines()


def test_a_panel_after_many_failed_attempts_fits_the_terminal() -> None:
    view, console = _view(80, 20)
    view.attempt_started("design", 1, 5, "m")
    view.token("line of answer\n" * 60)
    for attempt in range(1, 6):
        view.attempt_failed("design", attempt, 5, REASON)

    lines = _lines(console, view)

    assert len(lines) <= 20
    assert all(console.measure(line).maximum <= 80 for line in lines)
    assert "earlier attempt(s) failed too" in "\n".join(lines)


def test_text_a_terminal_may_mis_measure_is_not_drawn_while_live() -> None:
    view, console = _view()
    view.attempt_started("design", 1, 5, "m")
    view.token(BENGALI + "\n")
    view.attempt_failed("design", 1, 5, REASON)

    shown = "\n".join(_lines(console, view))

    assert "আ" not in shown and "?" in shown
    assert "Aisha bint Abu Bakr" in shown  # the readable part stays


def test_display_safe_keeps_latin_and_arabic_and_drops_controls() -> None:
    assert display_safe("abc\tdef\x00\x07") == "abc def"
    assert display_safe("عائشة") == "عائشة"
    assert display_safe("a" + "আবূ" + "b") == "a?b"


def test_a_failed_stage_keeps_every_reason_in_full_for_the_summary() -> None:
    view, _ = _view()
    view.attempt_failed("design", 1, 5, REASON)
    view.attempt_failed("design", 2, 5, "second")

    summary = view.failure_summary(limit=60)

    assert len(summary) == 2 and summary[0].endswith("...") and summary[1] == "Attempt 2/5: second"
    assert BENGALI not in summary[1]  # (kept verbatim only in view.failures)
    assert view.failures[0][2] == REASON


def test_other_agents_still_use_the_unchanged_stream_view() -> None:
    import gtaf_factory.cli.driver as driver

    source = open(driver.__file__, encoding="utf-8").read()
    assert source.count("DesignStreamView(") == 1  # only the Design run
    assert source.count("StreamView(ctx.console") >= 1  # the PM run keeps the shared one
