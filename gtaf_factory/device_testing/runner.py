"""Drive one backend through preflight, submit, poll and collect, with a deadline.

The only place that knows the order of the calls and what to do when one fails, so every backend
gets the same timeout and cancellation behaviour.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from gtaf_factory.device_testing.backend import (
    BackendUnavailable,
    DeviceTestBackend,
    DeviceTestTimeout,
)
from gtaf_factory.device_testing.models import (
    DeviceTestRequest,
    DeviceTestResult,
    RunHandle,
    RunState,
)

DEFAULT_POLL_SECONDS = 10.0

T = TypeVar("T")


def run_device_tests(
    backend: DeviceTestBackend,
    request: DeviceTestRequest,
    dest: Path,
    *,
    poll_interval: float = DEFAULT_POLL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> DeviceTestResult:
    """Run ``request`` on ``backend`` and return what came back.

    Raises ``BackendUnavailable`` (also for any unexpected backend error: a bug or outage in the
    backend must never read as a failing test) and ``DeviceTestTimeout`` (the run is cancelled).
    """
    status = _guard(backend.preflight)
    if not status.ok:
        raise BackendUnavailable(status.message or f"{backend.name} is not ready")
    handle = _guard(lambda: backend.submit(request))
    deadline = clock() + request.timeout_seconds
    try:
        while True:
            progress = _guard(lambda: backend.poll(handle))
            if progress.state is RunState.FINISHED:
                break
            if clock() >= deadline:
                _cancel(backend, handle)
                raise DeviceTestTimeout(
                    f"{backend.name} run {handle.run_id} did not finish in "
                    f"{request.timeout_seconds}s"
                )
            sleep(poll_interval)
    except BackendUnavailable:
        _cancel(backend, handle)
        raise
    return _guard(lambda: backend.collect(handle, dest))


def _guard(call: Callable[[], T]) -> T:
    try:
        return call()
    except (BackendUnavailable, DeviceTestTimeout):
        raise
    except Exception as exc:  # noqa: BLE001 - any backend fault is infrastructure, not the code
        raise BackendUnavailable(f"backend error: {type(exc).__name__}: {str(exc)[:300]}") from exc


def _cancel(backend: DeviceTestBackend, handle: RunHandle) -> None:
    try:
        backend.cancel(handle)
    except Exception:  # noqa: BLE001 - cancelling is best effort; the original error matters
        pass
