"""Ctrl+C while a stage runs: ask once, then either carry on or unwind cleanly.

While a stage runs the terminal is not in raw mode, so Ctrl+C arrives as SIGINT. The handler
installed here (main thread only) pauses the live panel and asks "Stop and leave the workflow
resumable? (y/N)":

* **No** (or just Enter): the handler returns and the stage carries on as if nothing happened.
* **Yes**: it raises ``KeyboardInterrupt`` in the stage's own thread. LangGraph runs a
  single-node step inline in the calling thread, so the exception unwinds the running service
  through its normal ``finally`` blocks (the engineering run closes its container and records the
  interruption). Whatever the stage had not committed is dropped, so the workflow stays at its last
  committed state, from which it resumes.
* A **second Ctrl+C while the question is open** (it arrives as a key press then) ends the process
  at once.

On Windows a Python signal handler only runs when the main thread is back in Python; a stage that is
blocked inside a long system wait (the sandbox container) answers Ctrl+C when that wait returns.
"""

from __future__ import annotations

import os
import signal
import threading
from collections.abc import Callable
from types import FrameType, TracebackType

FORCE_EXIT_CODE = 130


class InterruptGuard:
    def __init__(
        self,
        ask_stop: Callable[[], bool],
        *,
        pause: Callable[[], None] = lambda: None,
        resume: Callable[[], None] = lambda: None,
        force_exit: Callable[[int], None] = os._exit,
        install: bool = True,
    ) -> None:
        self._ask_stop = ask_stop
        self._pause = pause
        self._resume = resume
        self._force_exit = force_exit
        self._install = install
        self._asking = False
        self._previous: object = None
        self._installed = False

    def handle(self, signum: int | None = None, frame: FrameType | None = None) -> None:
        """What Ctrl+C does. Public so it can be exercised without a real signal."""
        if self._asking:
            self._force_exit(FORCE_EXIT_CODE)
            return
        self._asking = True
        stop = False
        try:
            self._pause()
            try:
                stop = self._ask_stop()
            except (KeyboardInterrupt, EOFError):
                self._force_exit(FORCE_EXIT_CODE)  # a second Ctrl+C, or the input is gone
                return
        finally:
            self._asking = False
            self._resume()
        if stop:
            raise KeyboardInterrupt

    def __enter__(self) -> InterruptGuard:
        if self._install and threading.current_thread() is threading.main_thread():
            self._previous = signal.signal(signal.SIGINT, self.handle)
            self._installed = True
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._installed:
            signal.signal(signal.SIGINT, self._previous)  # type: ignore[arg-type]
            self._installed = False
