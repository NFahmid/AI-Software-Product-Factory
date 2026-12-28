"""The coding-harness abstraction (NFR-03, requirement 9.5).

The Engineering Agent and the orchestrator depend only on this interface and on
``gtaf_factory.agents.engineer.models``; the concrete coding tool (OpenCode today) lives behind it
under ``integrations/`` and is selected by configuration (``gtaf_factory.agents.engineer.factory``).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from gtaf_factory.agents.engineer.models import CodingResult, CodingTask


@dataclass(frozen=True, slots=True)
class AgentActivity:
    """One thing the coding tool did while it worked, in words that do not name the tool.

    ``kind``: ``edit`` (changed part of a file), ``write`` (wrote a whole file), ``read``,
    ``search`` (grep, glob, list), ``run`` (a shell command), ``note`` (the tool said something) or
    ``usage`` (the totals so far, in ``text``). ``text`` is the file or command and ``detail``
    how it went. Never contains a secret: the text comes from output the runner already redacted.
    """

    kind: str
    text: str
    detail: str | None = None


ActivityObserver = Callable[[AgentActivity], None]


class CodingHarness(ABC):
    """Runs one coding task with some coding tool and reports a normalised result.

    Contract for every implementation of ``run``:

    * Operates inside ``workspace`` only and never touches paths outside it.
    * Enforces ``task.timeout_seconds`` itself (from outside the tool).
    * Captures logs, exit status and, where the tool reports them, tokens and cost.
    * Never leaks harness-specific exceptions: expected failures (timeout, tool or
      model failure, no changes, ...) come back as a ``CodingResult`` with a failure
      status and category. Redacting secrets from captured output is the harness's job.
    """

    # Reported as ``CodingResult.harness_name``.
    name: ClassVar[str]

    #: Told what the tool is doing while ``run`` is in progress (a harness that cannot stream
    #: never calls it). Observation only: whatever it does cannot change the result, and the
    #: harness ignores anything it raises. Called from the thread that is in ``run``'s
    #: runtime, so it must be thread-safe.
    on_activity: ActivityObserver | None = None

    @abstractmethod
    def run(self, task: CodingTask, workspace: Path) -> CodingResult:
        """Execute ``task`` in ``workspace`` and return its result."""
