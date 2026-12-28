"""A scripted backend for tests and rehearsals: no device, no network, deterministic results.

``scenario`` picks what the run ends with: ``pass``, ``fail`` (a test case fails), ``crash``
(the app crashes on launch), ``inconclusive`` (the backend gave up), ``unavailable`` (preflight
refuses, as with bad credentials or used-up quota) or ``hang`` (never finishes, for timeouts).
"""

from __future__ import annotations

import itertools
from pathlib import Path

from gtaf_factory.device_testing.backend import BackendUnavailable
from gtaf_factory.device_testing.models import (
    BackendStatus,
    DeviceResult,
    DeviceSpec,
    DeviceTestRequest,
    DeviceTestResult,
    RunHandle,
    RunProgress,
    RunState,
    TestCaseResult,
    Verdict,
)

SCENARIOS = ("pass", "fail", "crash", "inconclusive", "unavailable", "hang")
# 1x1 transparent PNG: a real image file, so viewers and size checks behave.
_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360000002000001e221bc330000000049454e44ae426082"
)
_ids = itertools.count(1)


class FakeBackend:
    name = "fake"

    def __init__(
        self,
        scenario: str = "pass",
        *,
        polls_until_done: int = 1,
        screenshots: int = 2,
        cost: float | None = 0.0,
    ) -> None:
        if scenario not in SCENARIOS:
            raise ValueError(f"unknown scenario {scenario!r} (known: {', '.join(SCENARIOS)})")
        self.scenario = scenario
        self.polls_until_done = polls_until_done
        self.screenshots = screenshots
        self.cost = cost
        self.calls: list[str] = []
        self._requests: dict[str, DeviceTestRequest] = {}
        self._polls: dict[str, int] = {}

    def preflight(self) -> BackendStatus:
        self.calls.append("preflight")
        if self.scenario == "unavailable":
            return BackendStatus(ok=False, message="fake backend: credentials rejected")
        return BackendStatus(ok=True, message="fake backend ready", version="fake-1")

    def submit(self, request: DeviceTestRequest) -> RunHandle:
        self.calls.append("submit")
        if self.scenario == "unavailable":
            raise BackendUnavailable("fake backend: quota exhausted")
        run_id = f"fake-{next(_ids)}"
        self._requests[run_id] = request
        self._polls[run_id] = 0
        return RunHandle(backend=self.name, run_id=run_id, url=f"https://fake.invalid/{run_id}")

    def poll(self, handle: RunHandle) -> RunProgress:
        self.calls.append("poll")
        self._polls[handle.run_id] += 1
        if self.scenario == "hang":
            return RunProgress(state=RunState.RUNNING, detail="still running")
        if self._polls[handle.run_id] < self.polls_until_done:
            return RunProgress(state=RunState.RUNNING, detail="running")
        return RunProgress(state=RunState.FINISHED)

    def collect(self, handle: RunHandle, dest: Path) -> DeviceTestResult:
        self.calls.append("collect")
        request = self._requests[handle.run_id]
        dest.mkdir(parents=True, exist_ok=True)
        devices = [self._device_result(i, spec, dest) for i, spec in enumerate(request.devices)]
        return DeviceTestResult(
            backend=self.name,
            run_id=handle.run_id,
            url=handle.url,
            devices=devices,
            duration_seconds=12.5,
            cost_estimate=self.cost,
        )

    def cancel(self, handle: RunHandle) -> None:
        self.calls.append("cancel")

    def _device_result(self, index: int, spec: DeviceSpec, dest: Path) -> DeviceResult:
        shots = []
        for n in range(self.screenshots):
            name = f"device{index}-shot{n}.png"
            (dest / name).write_bytes(_PNG)
            shots.append(name)
        logcat = f"device{index}-logcat.txt"
        verdict = {
            "pass": Verdict.PASSED,
            "fail": Verdict.FAILED,
            "crash": Verdict.CRASHED,
            "inconclusive": Verdict.INCONCLUSIVE,
        }[self.scenario]
        (dest / logcat).write_text(f"fake logcat, verdict {verdict.value}\n", encoding="utf-8")
        cases: list[TestCaseResult] = []
        message = ""
        if verdict is Verdict.FAILED:
            cases = [
                TestCaseResult(name="opens_home", verdict=Verdict.PASSED),
                TestCaseResult(
                    name="saves_bookmark", verdict=Verdict.FAILED, message="expected 1 item, got 0"
                ),
            ]
            message = "1 of 2 test cases failed"
        elif verdict is Verdict.CRASHED:
            message = "FATAL EXCEPTION: main (app crashed on launch)"
        elif verdict is Verdict.INCONCLUSIVE:
            message = "the device could not be provisioned"
        return DeviceResult(
            device=spec,
            verdict=verdict,
            crashed_on_launch=verdict is Verdict.CRASHED,
            message=message,
            test_cases=cases,
            logcat=logcat,
            screenshots=shots,
            video_url=f"https://fake.invalid/video/{index}" if shots else None,
        )
