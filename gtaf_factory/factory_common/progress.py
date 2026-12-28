"""What a front-end can watch while a stage runs: generation attempts and streamed text.

A service that is given a ``ProgressSink`` reports to it; a service without one behaves exactly as
before (no streaming, no calls). The sink is observation only: nothing a sink does can change the
outcome of a stage, and the services never read anything back from it.

All methods are no-ops here, so a front-end overrides only what it shows. They may be called from
a worker thread (LangGraph runs graph nodes on one), so an implementation must be thread-safe.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from gtaf_factory.factory_common.redaction import scrub

REASON_CHARS = 160


def short_reason(text: str) -> str:
    """The first line of a rejection message, secret-free and short enough for one screen line."""
    lines = [line.strip() for line in scrub(text).splitlines() if line.strip()]
    first = lines[0] if lines else "rejected"
    return first if len(first) <= REASON_CHARS else first[: REASON_CHARS - 3] + "..."


class ProgressSink:
    """Observer of one agent stage (``pm``, ``design``, ``review``)."""

    def attempt_started(
        self, stage: str, attempt: int, max_attempts: int, model: str | None
    ) -> None:
        """A generation attempt begins (``attempt`` counts from 1)."""

    def token(self, text: str) -> None:
        """A piece of the model's answer arrived. Text of a failed attempt is never reused: the
        next ``attempt_started`` starts the answer afresh."""

    def thinking(self, chars: int) -> None:
        """The model sent ``chars`` characters of reasoning before its answer (the text itself is
        not passed on): proof it is working while ``token`` has not been called yet."""

    def attempt_failed(self, stage: str, attempt: int, max_attempts: int, reason: str) -> None:
        """The answer of this attempt was rejected (``reason`` is short and secret-free); another
        attempt follows unless ``attempt == max_attempts``."""

    def step_started(self, stage: str, text: str) -> None:
        """A concrete step of ``stage`` begins. ``text`` says what is being done and to what (a
        repository, a branch, a commit), never a general phrase such as "working"."""

    def step_finished(self, stage: str, result: str | None = None, *, ok: bool = True) -> None:
        """The step that was started last has ended. ``result`` is what came out of it (short and
        secret-free, for example "421 files, languages: python, js"); ``ok=False``: it failed and
        ``result`` says why."""

    def line(self, stage: str, text: str) -> None:
        """One line of what the running step is doing right now: a line of an image build, a
        package install, a check that just finished. Shown while the step runs, then dropped."""

    def activity(self, stage: str, kind: str, text: str, detail: str | None = None) -> None:
        """One thing a coding agent just did inside a step: ``kind`` is ``edit``, ``write``,
        ``read``, ``search``, ``run``, ``note`` or ``usage``; ``text`` is what it did to what (a
        file path, a command), ``detail`` how it went (``+12 -3``, ``exit 1``). Unlike ``line``
        these are kept and counted: the view lists the recent ones and totals the files touched."""


class StepHandle:
    """Lets the code inside a reported step say what came out of it."""

    def __init__(self) -> None:
        self.result: str | None = None
        #: Set to False when the step ran to its end but its outcome is a failure (tests that ran
        #: and failed); an exception ends it as failed anyway.
        self.ok = True


def _observe(call: Callable[[], None]) -> None:
    """A sink only watches: whatever it does can never change the outcome of a stage."""
    try:
        call()
    except Exception:  # noqa: BLE001 - an observer must not break the thing observed
        pass


@contextmanager
def reported_step(progress: ProgressSink | None, stage: str, text: str) -> Iterator[StepHandle]:
    """Report one step of ``stage`` to ``progress`` (nothing happens when it is ``None``).

    ::

        with reported_step(sink, "repo_profile", f"Cloning {project}") as step:
            clone = ...
            step.result = f"commit {sha[:8]}"

    An exception ends the step as failed (the exception's first line, or ``step.result`` if the
    code set one first) and then propagates unchanged.
    """
    handle = StepHandle()
    if progress is not None:
        _observe(lambda: progress.step_started(stage, text))
    try:
        yield handle
    except BaseException as exc:
        if progress is not None:
            if isinstance(exc, KeyboardInterrupt):
                reason = "interrupted"
            else:
                reason = handle.result or short_reason(str(exc).strip() or type(exc).__name__)
            _observe(lambda: progress.step_finished(stage, reason, ok=False))
        raise
    if progress is not None:
        _observe(lambda: progress.step_finished(stage, handle.result, ok=handle.ok))
