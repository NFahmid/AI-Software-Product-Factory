"""A spend cap shared by every model call of one workflow's evaluation (walk, judge, diagnosis)."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal


class BudgetExceeded(RuntimeError):
    """The next model call would start after the evaluation's spend cap was reached."""


@dataclass
class CostBudget:
    limit_usd: float
    spent: Decimal = field(default_factory=lambda: Decimal("0"))
    calls: int = 0
    unpriced_calls: int = 0

    def check(self, what: str) -> None:
        if self.spent >= Decimal(str(self.limit_usd)):
            raise BudgetExceeded(
                f"Stopped before {what}: this evaluation already spent ${self.spent:.4f} of its "
                f"${self.limit_usd:.2f} cap (SELF_IMPROVE_MAX_COST_USD_PER_WORKFLOW)."
            )

    def add(self, cost_usd: float | Decimal | None) -> None:
        self.calls += 1
        if cost_usd is None:
            self.unpriced_calls += 1
            return
        self.spent += Decimal(str(cost_usd))

    @property
    def spent_usd(self) -> float:
        return float(self.spent)
