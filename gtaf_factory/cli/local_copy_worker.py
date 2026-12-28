"""The background worker that takes before/after screenshots while the workflow goes on.

One worker thread per CLI process runs the captures one at a time, so at most one capture runs
at once (and therefore at most one per local copy). ``LocalCopyTracker`` queues
``(workflow, iteration)`` after an iteration reached the local copy; the capture overlaps with CI
and the review and is never waited for (NFR-LC-5). A newer iteration of the same workflow
replaces a queued, not yet started, older one: the viewer only needs the latest to be there when
the person looks.

The worker never raises into the CLI: the service it drives is fail-open, and anything that still
escapes is logged. On exit a running capture gets ``exit_grace_seconds`` to finish; after that its
containers are removed (``reap``), so quitting never leaves a browser or a dev server running.
"""

from __future__ import annotations

import threading
import uuid
from collections import deque
from collections.abc import Callable
from typing import Any, Protocol

from gtaf_factory.factory_common.redaction import get_logger

logger = get_logger(__name__)

DEFAULT_EXIT_GRACE_SECONDS = 30.0


class ShotRunner(Protocol):
    def capture_iteration(self, workflow_id: uuid.UUID, iteration: int) -> Any: ...


class ShotWorker:
    def __init__(
        self,
        service: ShotRunner,
        *,
        exit_grace_seconds: float = DEFAULT_EXIT_GRACE_SECONDS,
        reap: Callable[[uuid.UUID], Any] | None = None,
        on_result: Callable[[uuid.UUID, int, Any], None] | None = None,
    ) -> None:
        self._service = service
        self._grace = exit_grace_seconds
        self._reap = reap
        self._on_result = on_result
        self._queue: deque[tuple[uuid.UUID, int]] = deque()
        self._condition = threading.Condition()
        self._thread: threading.Thread | None = None
        self._stopping = False
        self._running: tuple[uuid.UUID, int] | None = None
        self.completed: list[tuple[uuid.UUID, int, Any]] = []

    # ----- queueing ---------------------------------------------------------------------------

    def enqueue(self, workflow_id: uuid.UUID, iteration: int) -> None:
        """Queue a capture. A queued older iteration of the same workflow is dropped."""
        with self._condition:
            if self._stopping:
                return
            self._queue = deque(
                (wf, n) for wf, n in self._queue if not (wf == workflow_id and n <= iteration)
            )
            self._queue.append((workflow_id, iteration))
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._loop, name="local-copy-shots", daemon=True
                )
                self._thread.start()
            self._condition.notify()

    @property
    def pending(self) -> int:
        with self._condition:
            return len(self._queue) + (1 if self._running is not None else 0)

    @property
    def running(self) -> tuple[uuid.UUID, int] | None:
        return self._running

    # ----- the loop ---------------------------------------------------------------------------

    def _loop(self) -> None:
        while True:
            with self._condition:
                while not self._queue and not self._stopping:
                    self._condition.wait()
                if self._stopping and not self._queue:
                    return
                if self._stopping:
                    return  # queued captures are dropped on exit; only a running one is awaited
                workflow_id, iteration = self._queue.popleft()
                self._running = (workflow_id, iteration)
            outcome: Any = None
            try:
                outcome = self._service.capture_iteration(workflow_id, iteration)
            except Exception:  # noqa: BLE001 - the service is fail open; this is a last resort
                logger.exception("shots: capture escaped its own error handling")
            finally:
                with self._condition:
                    self._running = None
                    self.completed.append((workflow_id, iteration, outcome))
                    self._condition.notify_all()
            if self._on_result is not None:
                try:
                    self._on_result(workflow_id, iteration, outcome)
                except Exception:  # noqa: BLE001
                    logger.exception("shots: result callback failed")

    # ----- shutdown ---------------------------------------------------------------------------

    def wait_idle(self, timeout: float) -> bool:
        """Block until nothing is queued or running (tests); False on timeout."""
        with self._condition:
            return self._condition.wait_for(
                lambda: not self._queue and self._running is None, timeout=timeout
            )

    def stop(self) -> None:
        """Stop taking work. A running capture is given the grace period, then its containers
        are removed; queued ones are dropped."""
        with self._condition:
            self._stopping = True
            self._queue.clear()
            thread, running = self._thread, self._running
            self._condition.notify_all()
        if thread is None:
            return
        thread.join(self._grace if running is not None else 5)
        if thread.is_alive() and running is not None and self._reap is not None:
            try:
                self._reap(running[0])
            except Exception:  # noqa: BLE001 - nothing more can be done on the way out
                logger.exception("shots: could not remove the capture's containers")
            thread.join(5)
