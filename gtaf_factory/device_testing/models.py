"""Backend-neutral models for on-device tests (request, progress, result).

Nothing here knows Firebase, adb or any other backend. A backend turns a ``DeviceTestRequest``
into a ``DeviceTestResult``; the CI host check (``gtaf_factory.device_testing.check``) turns that into the
same ``CheckResult`` rows every other check produces.

Artefact files (screenshots, logcat) are named relative to the directory ``collect`` was given,
so a result can be moved or stored without rewriting paths.
"""

from __future__ import annotations

import enum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Verdict(enum.StrEnum):
    """What happened on one device. Ordered worst-first in ``WORST_FIRST``."""

    PASSED = "passed"
    FAILED = "failed"  # a test case failed
    CRASHED = "crashed"  # the app crashed (a Robo test finds these)
    INCONCLUSIVE = "inconclusive"  # the backend could not finish: says nothing about the app
    SKIPPED = "skipped"  # the device does not support the APK, or was not used


WORST_FIRST = (
    Verdict.CRASHED,
    Verdict.FAILED,
    Verdict.INCONCLUSIVE,
    Verdict.SKIPPED,
    Verdict.PASSED,
)

TestKind = Literal["robo", "instrumentation"]


class DeviceSpec(_Model):
    """One device of the matrix: backend-specific model id, Android API level, locale."""

    model: str = Field(min_length=1)
    version: str = Field(min_length=1, description="Android API level, e.g. '34'.")
    locale: str = "en"
    orientation: Literal["portrait", "landscape"] = "portrait"

    @property
    def label(self) -> str:
        return f"{self.model} / API {self.version} / {self.locale} / {self.orientation}"


class DeviceTestRequest(_Model):
    apk: Path
    test_apk: Path | None = None
    kind: TestKind = "robo"
    devices: list[DeviceSpec] = Field(min_length=1)
    timeout_seconds: int = Field(gt=0)

    @property
    def device_minutes(self) -> int:
        """The most device time this request can use (whole minutes per device, rounded up)."""
        return len(self.devices) * -(-self.timeout_seconds // 60)


class BackendStatus(_Model):
    ok: bool
    message: str = ""
    version: str | None = None


class RunHandle(_Model):
    backend: str
    run_id: str
    url: str | None = None


class RunState(enum.StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    FINISHED = "finished"


class RunProgress(_Model):
    state: RunState
    detail: str = ""


class TestCaseResult(_Model):
    __test__ = False  # not a pytest class

    name: str
    verdict: Verdict
    message: str = ""


class DeviceResult(_Model):
    device: DeviceSpec
    verdict: Verdict
    crashed_on_launch: bool = False
    message: str = ""
    test_cases: list[TestCaseResult] = Field(default_factory=list)
    logcat: str | None = Field(default=None, description="File name inside the artefact folder.")
    screenshots: list[str] = Field(default_factory=list)
    video_url: str | None = None


class DeviceTestResult(_Model):
    backend: str
    run_id: str
    url: str | None = None
    devices: list[DeviceResult] = Field(min_length=1)
    duration_seconds: float = Field(default=0.0, ge=0)
    cost_estimate: float | None = Field(default=None, ge=0, description="USD, if known.")

    @property
    def verdict(self) -> Verdict:
        """The worst verdict across devices."""
        found = {d.verdict for d in self.devices}
        return next(v for v in WORST_FIRST if v in found)

    @property
    def screenshot_count(self) -> int:
        return sum(len(d.screenshots) for d in self.devices)
