"""How numbers and costs are shown. One place, so every screen says the same thing.

Cost rules (``cost_text``): a figure is what the provider reported, never a guess.

* all runs reported a cost:    ``$0.0421 this month (est.)``
* some did not:                ``≥ $0.0421 (3 runs have no cost data)``
* none did, but tokens exist:  ``12,300 tokens in / 4,100 out · cost not recorded``
* nothing ran in the period:   ``$0.0000 this month (no runs)``
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from gtaf_factory.orchestrator.costs import CostCoverage, SpendTotals

UNKNOWN = "unknown"


@dataclass(frozen=True)
class Glyphs:
    ok: str
    running: str
    pending: str
    failed: str
    at_least: str
    dot: str
    arrow: str
    ellipsis: str
    block: str
    crumb: str


UNICODE_GLYPHS = Glyphs("✓", "●", "○", "✗", "≥", "·", "→", "…", "■", "›")
ASCII_GLYPHS = Glyphs("v", "*", "o", "x", ">=", "-", "->", "...", "#", ">")


def glyphs_for(encoding: str | None, plain: bool = False) -> Glyphs:
    """Unicode symbols when the terminal can show them and the user did not ask for plain."""
    if plain or not (encoding or "").lower().replace("-", "").startswith("utf"):
        return ASCII_GLYPHS
    return UNICODE_GLYPHS


def usd(value: Decimal | float | None, places: int = 4) -> str:
    """A dollar figure; ``unknown`` for None (never ``$0``)."""
    if value is None:
        return UNKNOWN
    return f"${Decimal(str(value)):.{places}f}"


def tokens(value: int | None) -> str:
    return UNKNOWN if value is None else f"{value:,}"


def duration(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    total = int(round(seconds))
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def runs(n: int) -> str:
    return f"{n} run" + ("" if n == 1 else "s")


def cost_text(totals: SpendTotals, period: str, g: Glyphs = UNICODE_GLYPHS) -> str:
    """The spend of a period under the display rules above (``period``: ``this month``...)."""
    coverage = totals.coverage
    if coverage is CostCoverage.NONE_RUN:
        return f"{usd(0)} {period} (no runs)"
    if coverage is CostCoverage.FULL:
        return f"{usd(totals.cost_usd)} {period} (est.)"
    if coverage is CostCoverage.PARTIAL:
        missing = totals.executions_without_cost
        verb = "has" if missing == 1 else "have"
        return f"{g.at_least} {usd(totals.cost_usd)} {period} ({runs(missing)} {verb} no cost data)"
    token_part = ""
    if totals.input_tokens or totals.output_tokens:
        token_part = f"{totals.input_tokens:,} tokens in / {totals.output_tokens:,} out {g.dot} "
    return f"{token_part}cost not recorded {period}"
