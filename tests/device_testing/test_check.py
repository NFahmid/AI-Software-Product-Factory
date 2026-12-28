"""The ``device-tests`` host check, and what the CI gate does with each outcome."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from gtaf_factory.device_testing import FakeBackend
from gtaf_factory.device_testing.check import CHECK_NAME, device_tests_check
from gtaf_factory.schemas.ci_result import CheckStatus, CiFailureCategory
from gtaf_factory.validation_engine import GateOutcome, evaluate_ci_gate, parse_validation_config
from gtaf_factory.validation_engine.gate import BlockCode
from gtaf_factory.validation_engine.recording import _with_host_checks
from tests.validation_engine.support import ci_content, run_of

APK = "build/app/outputs/flutter-apk/app-debug.apk"


def config(**over):
    fields = {
        "backend": "fake",
        "apk": APK,
        "devices": [{"model": "MediumPhone.arm", "version": "34"}],
        **over,
    }
    text = (
        "checks:\n  - {name: build, command: 'flutter build apk --debug'}\n"
        f"device_tests: {json.dumps(fields)}\n"
    )
    return parse_validation_config(text).device_tests


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    apk = tmp_path / "repo" / APK
    apk.parent.mkdir(parents=True)
    apk.write_bytes(b"apk")
    return tmp_path / "repo"


def make_check(tmp_path: Path, scenario: str, **over):
    return device_tests_check(
        config(**over),
        artifacts_dir=tmp_path / "artefacts",
        backend_factory=lambda name, **_: FakeBackend(scenario),
        poll_interval=0,
        sleep=lambda _s: None,
    )


def run_check(repo: Path, tmp_path: Path, scenario: str, **over):
    produced = make_check(tmp_path, scenario, **over)(repo)
    assert produced is not None
    return produced[0]


def gate_for(repo: Path, tmp_path: Path, scenario: str, **over):
    """Build -> device-tests host check -> stored-shape CI content -> gate decision."""
    run = run_of("build: flutter build apk --debug")
    run = _with_host_checks(run, repo, [make_check(tmp_path, scenario, **over)], lambda _r: None)
    content = ci_content(run)
    decision = evaluate_ci_gate(content, expected_iteration=1, artefact_id="a", artefact_version=1)
    return run, content, decision


def test_a_pass_adds_a_passed_row_with_screenshots_stored(repo, tmp_path):
    result = run_check(repo, tmp_path, "pass")

    assert result.name == CHECK_NAME and result.status is CheckStatus.PASSED
    assert "screenshots: device0-shot0.png" in result.stdout
    stored = list((tmp_path / "artefacts").glob("device-tests-*/device0-shot0.png"))
    assert len(stored) == 1


def test_a_failing_test_is_a_correctable_test_failure_when_required(repo, tmp_path):
    run, _content, decision = gate_for(repo, tmp_path, "fail", required=True)

    row = next(c for c in run.checks if c.name == CHECK_NAME)
    assert row.status is CheckStatus.FAILED
    assert row.failure_category is CiFailureCategory.TEST_FAILURE
    assert decision.outcome is GateOutcome.BLOCKED_CORRECTABLE and decision.correctable


def test_a_crash_is_reported_as_a_launch_crash(repo, tmp_path):
    result = run_check(repo, tmp_path, "crash", required=True)

    assert result.status is CheckStatus.FAILED
    assert "crashed on launch" in (result.failure_reason or "")


def test_an_advisory_failure_does_not_block(repo, tmp_path):
    _run, _content, decision = gate_for(repo, tmp_path, "crash")  # required defaults to false

    assert decision.passed
    assert [w.check for w in decision.warnings] == [CHECK_NAME]


def test_unavailable_backend_is_an_error_the_loop_cannot_fix_when_required(repo, tmp_path):
    run, content, decision = gate_for(repo, tmp_path, "unavailable", required=True)

    row = next(c for c in run.checks if c.name == CHECK_NAME)
    assert row.status is CheckStatus.ERROR
    assert row.failure_category is CiFailureCategory.BACKEND_UNAVAILABLE
    assert decision.outcome is GateOutcome.BLOCKED_NON_CORRECTABLE
    assert not decision.correctable, "no engineering iteration may be spent on it"
    assert [b.code for b in decision.blocking] == [BlockCode.SANDBOX_ERROR]
    assert content["status"] == "error"


def test_unavailable_backend_is_only_a_warning_when_advisory(repo, tmp_path):
    _run, _content, decision = gate_for(repo, tmp_path, "unavailable")

    assert decision.passed
    assert "backend unavailable" in decision.warnings[0].reason


def test_an_inconclusive_run_counts_as_unavailable_not_failed(repo, tmp_path):
    result = run_check(repo, tmp_path, "inconclusive", required=True)

    assert result.status is CheckStatus.ERROR
    assert result.failure_category is CiFailureCategory.BACKEND_UNAVAILABLE


def test_a_run_that_never_finishes_times_out(repo, tmp_path):
    ticks = iter(range(100))
    check = device_tests_check(
        config(required=True, timeout_seconds=1),
        artifacts_dir=tmp_path,
        backend_factory=lambda name, **_: FakeBackend("hang"),
        poll_interval=0,
        clock=lambda: float(next(ticks)),
        sleep=lambda _s: None,
    )
    result = check(repo)[0]

    assert result.status is CheckStatus.TIMED_OUT
    assert result.failure_category is CiFailureCategory.TIMEOUT


def test_no_apk_means_skipped_without_calling_the_backend(tmp_path):
    called: list[str] = []

    def factory(name, **_):
        called.append(name)
        return FakeBackend()

    result = device_tests_check(config(), artifacts_dir=tmp_path, backend_factory=factory)(
        tmp_path
    )[0]

    assert result.status is CheckStatus.SKIPPED and "build check" in result.failure_reason
    assert called == []


def test_an_unknown_backend_is_unavailable(repo, tmp_path):
    check = device_tests_check(config(backend="nope", required=True), artifacts_dir=tmp_path)
    result = check(repo)[0]

    assert result.status is CheckStatus.ERROR
    assert "unknown device-test backend" in result.failure_reason


def test_without_a_backend_name_the_default_is_used_or_the_check_is_skipped(repo, tmp_path):
    cfg = config(backend=None)
    skipped = device_tests_check(cfg, artifacts_dir=tmp_path)(repo)[0]
    assert skipped.status is CheckStatus.SKIPPED and "DEVICE_TEST_BACKEND" in skipped.failure_reason

    used = device_tests_check(
        cfg,
        artifacts_dir=tmp_path,
        default_backend="fake",
        backend_factory=lambda name, **_: FakeBackend("pass"),
        poll_interval=0,
        sleep=lambda _s: None,
    )(repo)[0]
    assert used.status is CheckStatus.PASSED


def test_a_glob_picks_the_newest_matching_apk(repo, tmp_path):
    older = repo / "build/app/outputs/flutter-apk/app-old-debug.apk"
    older.write_bytes(b"x")
    os.utime(older, (1, 1))
    seen: list[str] = []

    class Spy(FakeBackend):
        def submit(self, request):
            seen.append(request.apk.name)
            return super().submit(request)

    device_tests_check(
        config(apk="build/app/outputs/flutter-apk/*.apk"),
        artifacts_dir=tmp_path,
        backend_factory=lambda name, **_: Spy("pass"),
        poll_interval=0,
        sleep=lambda _s: None,
    )(repo)
    assert seen == ["app-debug.apk"]


def test_the_review_headline_names_the_backend_not_the_sandbox(repo, tmp_path):
    from gtaf_factory.schemas.ci_result import CiResultArtefact
    from gtaf_factory.validation_engine.review import _summary

    _run, content, _decision = gate_for(repo, tmp_path, "unavailable", required=True)
    headline = _summary(CiResultArtefact.model_validate(content)).headline

    assert "device-test backend was unavailable" in headline
    assert "the sandbox failed" not in headline
