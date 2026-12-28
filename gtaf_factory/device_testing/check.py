"""The ``device-tests`` CI host check: run the built APK on a backend and report like any check.

It runs on the host after the sandbox checks, only when the build check left an APK. Mapping into
the existing gate:

* every device passed          -> ``passed``
* an app crash or a failed test -> ``failed`` / ``TEST_FAILURE`` (correctable: it is the code)
* the run did not finish        -> ``timed_out`` / ``TIMEOUT``
* backend unreachable, bad credentials, quota used up, device could not be provisioned
  -> ``error`` / ``BACKEND_UNAVAILABLE`` for a required check, ``skipped`` for an optional one.
  The gate treats ``error`` as an infrastructure error (not correctable), so no engineering
  iteration is spent on it.

``required`` defaults to false (advisory), so a Robo finding unrelated to the change does not block.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtaf_factory.device_testing.backend import (
    BackendUnavailable,
    DeviceTestBackend,
    DeviceTestTimeout,
)
from gtaf_factory.device_testing.models import (
    DeviceResult,
    DeviceSpec,
    DeviceTestRequest,
    DeviceTestResult,
    Verdict,
)
from gtaf_factory.device_testing.registry import UnknownBackend, create_backend
from gtaf_factory.device_testing.runner import DEFAULT_POLL_SECONDS, run_device_tests
from gtaf_factory.schemas.ci_result import CheckKind, CheckStatus, CiFailureCategory
from gtaf_factory.validation_engine.config import DeviceTestsConfig
from gtaf_factory.validation_engine.models import CheckResult

CHECK_NAME = "device-tests"
_MAX_TEXT = 6000

HostResult = tuple[CheckResult, list[dict[str, Any]]]


def device_tests_check(
    config: DeviceTestsConfig,
    *,
    artifacts_dir: Path,
    default_backend: str | None = None,
    backend_options: dict[str, Any] | None = None,
    backend_factory: Callable[..., DeviceTestBackend] = create_backend,
    poll_interval: float = DEFAULT_POLL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Callable[[Path], HostResult | None]:
    """The host check for ``config``. ``artifacts_dir`` is where screenshots and logs are kept."""

    def host_check(repo: Path) -> HostResult | None:
        started = datetime.now(UTC)
        began = time.monotonic()
        backend_name = config.backend or default_backend
        command = f"device-tests ({config.kind} on {backend_name or 'no backend'})"

        def result(
            status: CheckStatus,
            *,
            reason: str | None = None,
            category: CiFailureCategory | None = None,
            stdout: str = "",
            required: bool | None = None,
        ) -> HostResult:
            return (
                CheckResult(
                    name=CHECK_NAME,
                    kind=CheckKind.TEST,
                    command=command,
                    required=config.required if required is None else required,
                    timeout_seconds=config.timeout_seconds,
                    status=status,
                    exit_code={CheckStatus.PASSED: 0, CheckStatus.FAILED: 1}.get(status),
                    started_at=started,
                    ended_at=datetime.now(UTC),
                    duration_seconds=time.monotonic() - began,
                    stdout=stdout[:_MAX_TEXT],
                    failure_category=category,
                    failure_reason=reason,
                ),
                [],
            )

        def unavailable(why: str, stdout: str = "") -> HostResult:
            if config.required:
                return result(
                    CheckStatus.ERROR,
                    reason=f"device-test backend unavailable: {why}",
                    category=CiFailureCategory.BACKEND_UNAVAILABLE,
                    stdout=stdout,
                )
            return result(
                CheckStatus.SKIPPED,
                reason=f"skipped: device-test backend unavailable: {why}",
                stdout=stdout,
            )

        if not backend_name:
            return result(
                CheckStatus.SKIPPED,
                reason="skipped: no device-test backend (set device_tests.backend or "
                "DEVICE_TEST_BACKEND)",
            )
        apk = _find(repo, config.apk)
        if apk is None:
            return result(
                CheckStatus.SKIPPED,
                reason=f"skipped: no APK matches {config.apk!r}; the build check must produce it",
            )
        test_apk = None
        if config.test_apk is not None:
            test_apk = _find(repo, config.test_apk)
            if test_apk is None:
                return result(
                    CheckStatus.SKIPPED,
                    reason=f"skipped: no test APK matches {config.test_apk!r}",
                )
        try:
            backend = backend_factory(backend_name, **(backend_options or {}))
        except UnknownBackend as err:
            return unavailable(str(err.args[0]))
        except Exception as err:  # noqa: BLE001 - a backend that cannot even start is unavailable
            return unavailable(f"could not start {backend_name}: {type(err).__name__}")
        request = DeviceTestRequest(
            apk=apk,
            test_apk=test_apk,
            kind=config.kind,
            devices=[DeviceSpec(**d.model_dump()) for d in config.devices],
            timeout_seconds=config.timeout_seconds,
        )
        dest = artifacts_dir / f"{CHECK_NAME}-{started.strftime('%Y%m%dT%H%M%S')}"
        try:
            outcome = run_device_tests(
                backend, request, dest, poll_interval=poll_interval, clock=clock, sleep=sleep
            )
        except BackendUnavailable as err:
            return unavailable(str(err))
        except DeviceTestTimeout as err:
            return result(
                CheckStatus.TIMED_OUT,
                reason=str(err),
                category=CiFailureCategory.TIMEOUT,
            )
        return _judge(outcome, dest, result, unavailable)

    return host_check


def _judge(outcome: DeviceTestResult, dest: Path, result, unavailable) -> HostResult:
    text = describe(outcome, dest)
    verdict = outcome.verdict
    if verdict in (Verdict.CRASHED, Verdict.FAILED):
        bad = [d for d in outcome.devices if d.verdict in (Verdict.CRASHED, Verdict.FAILED)]
        launch = any(d.crashed_on_launch for d in bad)
        reason = (
            f"{len(bad)} of {len(outcome.devices)} device(s) "
            f"{'crashed on launch' if launch else 'failed'}: "
            + "; ".join(f"{d.device.label}: {d.message or d.verdict.value}" for d in bad)
        )
        return result(
            CheckStatus.FAILED,
            reason=reason,
            category=CiFailureCategory.TEST_FAILURE,
            stdout=text,
        )
    if verdict is Verdict.INCONCLUSIVE:
        return unavailable("the backend could not finish the run on a device", text)
    if verdict is Verdict.SKIPPED:
        return result(
            CheckStatus.SKIPPED,
            reason="skipped: no device ran the APK (unsupported on every device of the matrix)",
            stdout=text,
        )
    return result(CheckStatus.PASSED, stdout=text)


def describe(outcome: DeviceTestResult, dest: Path) -> str:
    """The run as text for the CI result and the review: per device, links and stored files."""
    lines = [
        f"{outcome.backend} run {outcome.run_id}: {outcome.verdict.value} "
        f"({outcome.duration_seconds:.0f}s"
        + (f", about ${outcome.cost_estimate:.2f}" if outcome.cost_estimate else "")
        + ")"
    ]
    if outcome.url:
        lines.append(f"run page: {outcome.url}")
    for device in outcome.devices:
        lines.extend(_device_lines(device))
    lines.append(f"stored under: {dest}")
    return "\n".join(lines)


def _device_lines(device: DeviceResult) -> list[str]:
    head = f"- {device.device.label}: {device.verdict.value}"
    if device.message:
        head += f" ({device.message})"
    lines = [head]
    for case in device.test_cases:
        if case.verdict is not Verdict.PASSED:
            lines.append(f"    {case.verdict.value}: {case.name} {case.message}".rstrip())
    if device.screenshots:
        lines.append("    screenshots: " + ", ".join(device.screenshots))
    if device.logcat:
        lines.append(f"    logcat: {device.logcat}")
    if device.video_url:
        lines.append(f"    video: {device.video_url}")
    return lines


def _find(repo: Path, pattern: str) -> Path | None:
    """The newest file under ``repo`` matching ``pattern`` (never one outside the checkout)."""
    root = repo.resolve()
    found = []
    for path in repo.glob(pattern):
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved.is_file() and resolved.is_relative_to(root):
            found.append(resolved)
    return max(found, key=lambda p: p.stat().st_mtime) if found else None
