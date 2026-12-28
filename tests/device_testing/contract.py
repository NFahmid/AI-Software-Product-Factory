"""The suite every device-test backend must pass (the fake today; Firebase and adb later).

A backend's test module subclasses ``BackendContract`` and implements ``make(scenario)``: a
backend (real ones with their API mocked) that ends a run the way ``scenario`` says. Scenarios:
``pass``, ``fail``, ``crash``, ``unavailable``, ``hang``.
"""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest

from gtaf_factory.device_testing import (
    BackendUnavailable,
    DeviceSpec,
    DeviceTestBackend,
    DeviceTestRequest,
    DeviceTestTimeout,
    Verdict,
    run_device_tests,
)

PHONE = DeviceSpec(model="MediumPhone.arm", version="34")
TABLET = DeviceSpec(model="MediumTablet.arm", version="33", orientation="landscape")


def request(*devices: DeviceSpec, timeout: int = 60) -> DeviceTestRequest:
    return DeviceTestRequest(
        apk=Path("app-debug.apk"), devices=list(devices) or [PHONE], timeout_seconds=timeout
    )


class FakeClock:
    """Time that moves one second per reading, so a deadline arrives without waiting."""

    def __init__(self) -> None:
        self._ticks = itertools.count()

    def __call__(self) -> float:
        return float(next(self._ticks))


class BackendContract:
    def make(self, scenario: str) -> DeviceTestBackend:  # pragma: no cover - overridden
        raise NotImplementedError

    def run(self, backend: DeviceTestBackend, tmp_path: Path, req: DeviceTestRequest | None = None):
        return run_device_tests(
            backend,
            req or request(),
            tmp_path / "out",
            poll_interval=0,
            clock=FakeClock(),
            sleep=lambda _s: None,
        )

    def test_it_has_a_name_and_the_interface(self):
        backend = self.make("pass")
        assert isinstance(backend, DeviceTestBackend)
        assert backend.name

    def test_a_passing_run_reports_one_result_per_device_in_order(self, tmp_path):
        outcome = self.run(self.make("pass"), tmp_path, request(PHONE, TABLET))

        assert [d.device for d in outcome.devices] == [PHONE, TABLET]
        assert outcome.verdict is Verdict.PASSED
        assert outcome.backend and outcome.run_id

    def test_artefacts_are_files_inside_the_destination(self, tmp_path):
        outcome = self.run(self.make("pass"), tmp_path)
        dest = tmp_path / "out"

        for device in outcome.devices:
            names = [*device.screenshots, *([device.logcat] if device.logcat else [])]
            for name in names:
                assert Path(name).name == name, "artefacts are named relative to the folder"
                assert (dest / name).is_file()

    def test_a_failing_test_is_a_failed_verdict_with_the_failing_case(self, tmp_path):
        outcome = self.run(self.make("fail"), tmp_path)

        assert outcome.verdict is Verdict.FAILED
        failed = [c for d in outcome.devices for c in d.test_cases if c.verdict is Verdict.FAILED]
        assert failed and failed[0].name

    def test_a_crash_is_a_crashed_verdict(self, tmp_path):
        outcome = self.run(self.make("crash"), tmp_path)

        assert outcome.verdict is Verdict.CRASHED
        assert outcome.devices[0].message

    def test_an_unavailable_backend_raises_backend_unavailable(self, tmp_path):
        with pytest.raises(BackendUnavailable):
            self.run(self.make("unavailable"), tmp_path)

    def test_a_run_that_never_finishes_times_out_and_is_cancelled(self, tmp_path):
        backend = self.make("hang")
        with pytest.raises(DeviceTestTimeout):
            self.run(backend, tmp_path, request(timeout=5))
