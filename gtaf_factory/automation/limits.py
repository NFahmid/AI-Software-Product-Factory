"""The limits full automation works within: settings give the defaults, the menu may change them."""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields, replace
from typing import Any

from gtaf_factory.database.config import Settings
from gtaf_factory.database.config import settings as app_settings


@dataclass(frozen=True)
class AutomationLimits:
    #: Extra engineering runs granted once when the correction loop is used up.
    max_extra_iterations: int
    #: Most one task may spend in total, cost grants included (USD).
    max_cost_per_task_usd: float
    #: Most all automated tasks may spend in one UTC day (USD).
    daily_budget_usd: float
    #: Draft MRs of automated tasks waiting for review per repository at once; 0 means no limit.
    max_open_mrs_per_repo: int
    #: Tasks started per UTC day.
    max_tasks_per_day: int
    #: Temporary-failure retries per task.
    max_transient_retries: int
    #: Failed tasks in a row that turn automation off.
    failsafe_consecutive_failures: int

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


#: name -> (label shown in the menu, type, smallest, largest)
EDITABLE: dict[str, tuple[str, type, float, float]] = {
    "max_extra_iterations": ("Extra engineering runs when the loop is used up", int, 0, 5),
    "max_cost_per_task_usd": ("Most one task may spend (USD)", float, 1, 100),
    "daily_budget_usd": ("Most all tasks may spend per day (USD)", float, 1, 1000),
    "max_open_mrs_per_repo": (
        "Draft MRs waiting for review per repository (0: no limit)",
        int,
        0,
        200,
    ),
    "max_tasks_per_day": ("Tasks started per day", int, 1, 200),
    "max_transient_retries": ("Retries after a temporary failure", int, 0, 10),
    "failsafe_consecutive_failures": ("Failed tasks in a row that turn automation off", int, 1, 20),
}

#: Waits before each temporary-failure retry (seconds): 5, 15, 60 minutes, then 60 again.
RETRY_DELAYS_SECONDS: tuple[int, ...] = (300, 900, 3600)


def retry_delay(attempt: int) -> int:
    """Seconds to wait before retry number ``attempt`` (1-based)."""
    index = max(0, min(attempt - 1, len(RETRY_DELAYS_SECONDS) - 1))
    return RETRY_DELAYS_SECONDS[index]


def defaults(settings: Settings | None = None) -> AutomationLimits:
    s = settings or app_settings
    return AutomationLimits(
        max_extra_iterations=int(s.automation_max_extra_iterations),
        max_cost_per_task_usd=float(s.automation_max_cost_per_task_usd),
        daily_budget_usd=float(s.automation_daily_budget_usd),
        max_open_mrs_per_repo=int(s.automation_max_open_mrs_per_repo),
        max_tasks_per_day=int(s.automation_max_tasks_per_day),
        max_transient_retries=int(s.automation_max_transient_retries),
        failsafe_consecutive_failures=int(s.automation_failsafe_consecutive_failures),
    )


def coerce(name: str, value: Any) -> int | float:
    """``value`` as the type of limit ``name``, inside its range; ValueError otherwise."""
    if name not in EDITABLE:
        raise ValueError(f"unknown automation limit {name!r}")
    label, kind, low, high = EDITABLE[name]
    try:
        number = kind(str(value).strip().lstrip("$"))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}: {value!r} is not a number") from exc
    if not low <= number <= high:
        raise ValueError(f"{label}: must be from {low:g} to {high:g}")
    return number


def resolve(overrides: dict[str, Any] | None, settings: Settings | None = None) -> AutomationLimits:
    """The defaults with the menu's overrides on top (an invalid override is ignored)."""
    limits = defaults(settings)
    known = {f.name for f in fields(AutomationLimits)}
    changes: dict[str, Any] = {}
    for name, value in (overrides or {}).items():
        if name in known:
            try:
                changes[name] = coerce(name, value)
            except ValueError:
                continue
    return replace(limits, **changes)


__all__ = [
    "EDITABLE",
    "RETRY_DELAYS_SECONDS",
    "AutomationLimits",
    "coerce",
    "defaults",
    "resolve",
    "retry_delay",
]
