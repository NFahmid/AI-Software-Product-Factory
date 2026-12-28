"""The contract every device-test backend implements, and the errors it may raise."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from gtaf_factory.device_testing.models import (
    BackendStatus,
    DeviceTestRequest,
    DeviceTestResult,
    RunHandle,
    RunProgress,
)


class BackendUnavailable(Exception):
    """The backend cannot run the test: unreachable, bad credentials, quota used up, no device.

    This says nothing about the code under test. The CI gate treats it as an infrastructure
    error (stop and report), never as something the engineering agent can fix.
    """


class DeviceTestTimeout(Exception):
    """The run did not finish within the request's timeout (it was cancelled)."""


@runtime_checkable
class DeviceTestBackend(Protocol):
    name: str

    def preflight(self) -> BackendStatus:
        """Cheap check before anything is uploaded: credentials, quota, reachability."""
        ...

    def submit(self, request: DeviceTestRequest) -> RunHandle:
        """Start the run. Raise ``BackendUnavailable`` when it cannot be started."""
        ...

    def poll(self, handle: RunHandle) -> RunProgress: ...

    def collect(self, handle: RunHandle, dest: Path) -> DeviceTestResult:
        """Fetch the finished run's results; write screenshots and logs under ``dest``."""
        ...

    def cancel(self, handle: RunHandle) -> None: ...
