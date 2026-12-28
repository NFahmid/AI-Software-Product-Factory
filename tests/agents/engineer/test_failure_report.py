"""The failure report: what was expected, what was found, how far the run got, why, and what next.

Pure: it is built from dicts shaped like the stored ``ENGINEERING_RUN`` record, so these tests
need no database.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from gtaf_factory.agents.engineer.failure_report import (
    DEFAULT_GUIDE,
    GUIDE,
    PHASES,
    build_ci_failure_report,
    build_failure_report,
    format_traceback,
)
from gtaf_factory.agents.engineer.failures import RULES, check_result_consistency
from tests.agents.engineer.conftest import make_result


def suite_summary(phase: str, *, passed: bool, failed: int, ok: int, exit_code: int = 0) -> dict:
    return {
        "phase": phase,
        "command": ["pytest"],
        "status": "COMPLETED",
        "exit_code": exit_code,
        "passed": passed,
        "tests_passed": ok,
        "tests_failed": failed,
        "tests_errors": 0,
        "duration_seconds": 1.5,
        "output_tail": f"{failed} failed, {ok} passed",
    }


def failed_run(**overrides: Any) -> dict[str, Any]:
    run: dict[str, Any] = {
        "run_id": "eng-abc",
        "iteration": 1,
        "status": "FAILED",
        "failed_phase": "post_run_tests",
        "error_category": "VALIDATION_FAILED",
        "error_message": "post-run tests failed",
        "error_details": {},
        "error_traceback": "Traceback (most recent call last):\n  File x\nRunFailure: boom",
        "failure": {
            "category": "COMMAND_FAILURE",
            "reason": "POST_RUN_TESTS_FAILING",
            "retryable": False,
            "step": "post_run_tests",
            "message": "the tests failed after the change",
            "recommended_action": "HUMAN_INTERVENTION",
            "needs_human_intervention": True,
            "retries_exhausted": False,
            "cause": "RunFailure",
            "rule_id": None,
            "source_category": "VALIDATION_FAILED",
            "diagnostics": {},
            "attempts": [],
        },
        "retries": {"total": 0, "attempts": [], "budget_limit": 6, "budget_used": 0},
        "resume": {"number": 0, "previous_run_artefact_id": None},
        "last_valid_state": "READY_FOR_IMPLEMENTATION",
        "baseline_tests": suite_summary("baseline", passed=True, failed=0, ok=12),
        "post_run_tests": suite_summary("post_run", passed=False, failed=3, ok=9, exit_code=1),
        "harness": {
            "name": "opencode",
            "status": "SUCCESS",
            "exit_code": 0,
            "changed_files": ["app.py"],
            "model": "m",
            "provider": "p",
        },
        "changed_files": ["app.py"],
        "policy_checks": [{"stage": "after_harness", "passed": True, "violations": []}],
        "spent": {"input_tokens": 10, "output_tokens": 5, "estimated_cost_usd": 0.01},
        "traceability": {"story_artefact_id": "s1", "design_artefact_id": "d1"},
        "repository": {"name": "demo", "test_command": ["pytest", "-q"]},
        "handler_errors": [],
    }
    run.update(overrides)
    return run


# ----- the catalog ---------------------------------------------------------------------------


def test_every_failure_rule_says_what_it_expected_and_what_to_do() -> None:
    assert set(RULES) <= set(GUIDE), sorted(set(RULES) - set(GUIDE))
    for rule_id, (expected, steps) in GUIDE.items():
        assert expected.strip() and steps, rule_id
    assert DEFAULT_GUIDE[0] and DEFAULT_GUIDE[1]


def test_a_run_that_did_not_fail_has_no_report() -> None:
    assert build_failure_report({"status": "SUCCEEDED"}) is None


# ----- the report of a failing test run ----------------------------------------------------------


def test_the_report_names_what_was_expected_and_what_was_found() -> None:
    report = build_failure_report(failed_run(), max_resumes=10, workflow_id="wf")
    assert report is not None
    assert report["headline"].startswith("Engineering failed at 'Run the tests after")
    assert report["what"]["rule"] == "COMMAND_FAILURE.POST_RUN_TESTS_FAILING"
    assert "no more failures than the baseline" in report["expected"]
    assert report["actual"] == "the tests failed after the change"

    rows = {row["check"]: row for row in report["comparisons"]}
    assert rows["Repository tests before the agent"]["ok"] is True
    after = rows["Repository tests after the agent"]
    assert (
        after["ok"] is False and "3 failed" in after["actual"] and "exit code 1" in after["actual"]
    )
    assert rows["Coding agent"]["ok"] is True
    # the specifics of the difference, in numbers
    assert "Tests failing: 0 before the agent, 3 after." in report["differences"]
    assert "Tests passing: 12 before the agent, 9 after." in report["differences"]


def test_the_timeline_shows_how_far_the_run_got() -> None:
    report = build_failure_report(failed_run())
    assert report is not None
    result = {row["phase"]: row["result"] for row in report["timeline"]}
    assert [row["phase"] for row in report["timeline"]] == [name for name, _ in PHASES]
    assert result["baseline"] == result["harness"] == "completed"
    assert result["post_run_tests"] == "failed"
    assert result["commit"] == result["push"] == "not reached"
    assert report["what"]["phase_number"] == 10 and report["what"]["phase_total"] == len(PHASES)


def test_the_traceback_output_and_evidence_are_in_the_report() -> None:
    logs = {"post_run_tests": "FAILED tests/test_app.py::test_a\nAssertionError: 1 != 2"}
    report = build_failure_report(failed_run(), logs=logs, run_artefact_id="art-1")
    assert report is not None
    assert report["traceback"].endswith("RunFailure: boom")
    assert report["traceback_note"] is None
    assert any("AssertionError: 1 != 2" in item["text"] for item in report["output"])
    assert report["evidence"]["run_artefact_id"] == "art-1"
    assert report["evidence"]["test_command"] == ["pytest", "-q"]
    assert report["spent"]["input_tokens"] == 10


def test_a_record_without_a_traceback_says_why() -> None:
    old = build_failure_report(failed_run(error_traceback=None))
    assert old is not None and old["traceback"] is None
    assert "before tracebacks were kept" in old["traceback_note"]
    crashed = failed_run(error_traceback=None)
    crashed["failure"]["category"] = "INTERRUPTED"
    crashed["failure"]["reason"] = "UNSPECIFIED"
    killed = build_failure_report(crashed)
    assert killed is not None and "stopped or crashed" in killed["traceback_note"]


# ----- the other kinds of failure ------------------------------------------------------------


def test_a_result_that_disagrees_with_git_lists_the_files_on_each_side() -> None:
    result = make_result(exit_code=3, changed_files=["claimed.py"])
    problem = check_result_consistency(result, {"real.py"})
    assert problem is not None
    run = failed_run(
        failed_phase="harness",
        failure={**problem.summary(), "step": "harness"},
        baseline_tests=None,
        post_run_tests=None,
        changed_files=["real.py"],
        harness={"status": "SUCCESS", "exit_code": 3, "changed_files": ["claimed.py"]},
    )
    report = build_failure_report(run)
    assert report is not None
    joined = "\n".join(report["differences"])
    assert "Changed in git but not reported by the agent: real.py" in joined
    assert "Reported by the agent but not changed in git: claimed.py" in joined
    assert "its exit code was 3" in joined
    rows = {row["check"]: row for row in report["comparisons"]}
    assert rows["Files the agent reported vs files git shows"]["ok"] is False
    assert rows["Coding agent"]["ok"] is False


def test_a_policy_violation_lists_each_forbidden_path() -> None:
    run = failed_run(
        failed_phase="policy_check",
        failure={
            "category": "POLICY_VIOLATION",
            "reason": "FORBIDDEN_PATH",
            "message": "a forbidden path was changed",
            "recommended_action": "ABORT",
            "needs_human_intervention": True,
            "diagnostics": {"violations": [".github/workflow.yml"]},
        },
        policy_checks=[
            {
                "stage": "after_harness",
                "passed": False,
                "violations": [".github/workflow.yml", ".env"],
            }
        ],
        post_run_tests=None,
    )
    report = build_failure_report(run)
    assert report is not None
    assert "Policy violation: .env" in report["differences"]
    assert report["differences"].count("Policy violation: .github/workflow.yml") == 1
    policy = next(r for r in report["comparisons"] if r["check"].startswith("Policy check"))
    assert policy["ok"] is False and "2 violation(s)" in policy["actual"]
    assert any("Do not widen the policy" in step for step in report["next_steps"])


def test_a_run_with_no_changes_says_nothing_was_changed() -> None:
    run = failed_run(
        failed_phase="harness",
        failure={
            "category": "NO_CHANGES",
            "reason": "UNSPECIFIED",
            "message": "the agent changed nothing",
            "recommended_action": "HUMAN_INTERVENTION",
        },
        baseline_tests=None,
        post_run_tests=None,
        harness={"status": "NO_CHANGES", "exit_code": 0},
        changed_files=[],
    )
    report = build_failure_report(run)
    assert report is not None
    assert any(r["check"] == "Files changed" and not r["ok"] for r in report["comparisons"])
    assert report["expected"] == "the agent changes at least one file"


def test_an_unclassified_failure_still_gets_a_complete_report() -> None:
    report = build_failure_report({"status": "FAILED", "run_id": "eng-x"})
    assert report is not None
    assert report["what"]["rule"] == "UNKNOWN.UNSPECIFIED"
    assert report["timeline"] == [] and report["next_steps"]
    assert report["actual"] == "no message was stored"


# ----- retries and resumes -----------------------------------------------------------------


def test_the_report_counts_resumes_against_the_limit() -> None:
    run = failed_run(resume={"number": 4, "previous_run_artefact_id": "prev"})
    report = build_failure_report(run, max_resumes=10)
    assert report is not None
    assert report["resume"] == {
        "resumed_times": 4,
        "limit": 10,
        "remaining": 6,
        "previous_run_artefact_id": "prev",
    }
    spent = build_failure_report(failed_run(resume={"number": 10}), max_resumes=10)
    assert spent is not None and spent["resume"]["remaining"] == 0
    assert any("limit is 10" in step for step in spent["next_steps"])


def test_every_attempt_of_a_retried_step_is_listed() -> None:
    attempt = {
        "step": "harness",
        "attempt": 1,
        "outcome": "failed",
        "category": "MODEL_FAILURE",
        "reason": "RATE_LIMIT",
        "will_retry": True,
        "delay_seconds": 2.0,
        "message": "429",
    }
    run = failed_run(retries={"total": 1, "attempts": [attempt], "budget_limit": 6})
    report = build_failure_report(run)
    assert report is not None
    assert report["attempts"] == [attempt] and report["retries"]["total"] == 1


# ----- the traceback ----------------------------------------------------------------------------


def _raise_chain() -> None:
    try:
        raise ValueError("the inner cause")
    except ValueError as inner:
        raise RuntimeError("the outer failure") from inner


def test_the_traceback_has_the_whole_cause_chain() -> None:
    with pytest.raises(RuntimeError) as caught:
        _raise_chain()
    text = format_traceback(caught.value)
    assert "ValueError: the inner cause" in text
    assert "direct cause of the following exception" in text
    assert text.rstrip().endswith("RuntimeError: the outer failure")


def test_the_traceback_is_redacted_and_size_limited() -> None:
    secret = "SUPER-SECRET-VALUE-123"
    with pytest.raises(RuntimeError) as caught:
        raise RuntimeError(f"token {secret} was rejected " + "x" * 30_000)
    text = format_traceback(caught.value, lambda t: t.replace(secret, "[REDACTED]"), limit=2_000)
    assert secret not in text
    assert len(text) < 2_200 and "characters omitted" in text
    assert text.startswith("Traceback")
    short = format_traceback(
        RuntimeError(f"token {secret}"), lambda t: t.replace(secret, "[REDACTED]")
    )
    assert "token [REDACTED]" in short and secret not in short


def test_a_scrubber_that_fails_does_not_raise() -> None:
    def broken(_: str) -> str:
        raise RuntimeError("scrub failed")

    assert "could not be formatted" in format_traceback(ValueError("x"), broken)


# ----- the CI gate -----------------------------------------------------------------------------


def test_a_failing_ci_check_is_reported_with_its_output() -> None:
    ci = {
        "iteration": 2,
        "status": "failed",
        "counts": {"total": 3, "passed": 2, "failed": 1, "skipped": 0},
        "checks": [
            {"name": "lint", "status": "passed", "required": True, "exit_code": 0},
            {
                "name": "unit",
                "status": "failed",
                "required": True,
                "exit_code": 1,
                "duration_seconds": 4.0,
                "stdout": {"text": "1 failed"},
                "stderr": {"text": "AssertionError"},
            },
        ],
    }
    report = build_ci_failure_report(ci, run={"run_id": "eng-1"}, workflow_id="wf")
    assert report is not None and report["kind"] == "ci"
    assert report["headline"] == "CI failed: 1 of 3 check(s) did not pass (unit required)"
    (check,) = report["failing_checks"]
    assert check["expected"] == "status passed, exit code 0"
    assert check["actual"] == "status failed, exit code 1"
    assert [o["name"] for o in check["output"]] == ["stdout", "stderr"]
    assert build_ci_failure_report({"status": "passed", "checks": []}) is None


# ----- a harness timeout ------------------------------------------------------------------------


def event_stream() -> str:
    """OpenCode's JSON events: two edits, a slow analyzer run, a test run, and a last message."""

    def tool(at: int, name: str, args: dict, took_ms: int) -> dict:
        return {
            "type": "tool_use",
            "timestamp": at,
            "part": {
                "tool": name,
                "state": {
                    "status": "completed",
                    "input": args,
                    "time": {"start": at, "end": at + took_ms},
                },
            },
        }

    events = [
        tool(1_000, "edit", {"filePath": "/workspace/lib/date.dart"}, 100),
        tool(2_000, "bash", {"command": "flutter analyze\n  | tail"}, 207_800),
        tool(220_000, "bash", {"command": "flutter test"}, 75_400),
        {"type": "text", "timestamp": 300_000, "part": {"text": "Aligning the test."}},
    ]
    return "[truncated]\n" + "\n".join(json.dumps(e) for e in events) + "\n{broken"


def timed_out_run(**overrides: Any) -> dict[str, Any]:
    run = failed_run(
        failed_phase="harness",
        failure={
            "category": "TIMEOUT",
            "reason": "HARNESS_TIMEOUT",
            "retryable": True,
            "message": "the coding harness ended with TIMEOUT: OpenCode exceeded the 600s timeout",
            "recommended_action": "HUMAN_INTERVENTION",
            "needs_human_intervention": True,
            "diagnostics": {
                "duration_seconds": 610.9,
                "retry_stopped": "a clean state for a retry was not possible",
            },
        },
        post_run_tests=None,
        harness={"status": "TIMEOUT", "exit_code": 137, "duration_seconds": 610.9},
        patch_preserved=False,
        changed_files=["android/local.properties"],
    )
    run.update(overrides)
    return run


def test_a_timeout_says_how_long_what_took_the_time_and_why_there_was_no_retry() -> None:
    report = build_failure_report(timed_out_run(), logs={"harness_stdout": event_stream()})
    assert report is not None
    rows = {row["check"]: row for row in report["comparisons"]}
    assert rows["Time the agent needed"]["expected"].startswith("done within 600s")
    assert "killed after 610.9s" in rows["Time the agent needed"]["actual"]
    assert rows["Automatic retry"]["ok"] is False
    joined = "\n".join(report["differences"])
    assert "allowed 600s and was still working after 610.9s" in joined
    assert "flutter analyze | tail (207.8s)" in joined and "flutter test (75.4s)" in joined
    assert "No automatic retry was made: a clean state for a retry was not possible." in joined
    assert "OPENCODE_TIMEOUT_SECONDS" in " ".join(report["next_steps"])


def test_the_agents_activity_is_read_from_its_event_stream() -> None:
    report = build_failure_report(timed_out_run(), logs={"harness_stdout": event_stream()})
    assert report is not None
    activity = report["agent_activity"]
    assert activity["tool_calls"] == 3 and activity["last_event"] == "text"
    assert activity["span_seconds"] == 299.0
    assert [t["tool"] for t in activity["tools"]] == ["edit", "bash", "bash"]
    assert activity["slowest"][0]["seconds"] == 207.8
    assert activity["last_message"] == "Aligning the test."
    # the raw event stream is not repeated as "output"
    assert all("harness_stdout" not in item["name"] for item in report["output"])


def test_edits_that_were_not_kept_are_called_out() -> None:
    report = build_failure_report(timed_out_run(), logs={"harness_stdout": event_stream()})
    assert report is not None
    assert any(
        "/workspace/lib/date.dart" in line and "cannot be recovered" in line
        for line in report["differences"]
    )
    kept = build_failure_report(
        timed_out_run(patch_preserved=True), logs={"harness_stdout": event_stream()}
    )
    assert kept is not None and not any("cannot be recovered" in d for d in kept["differences"])


def test_a_log_that_is_not_an_event_stream_has_no_activity() -> None:
    report = build_failure_report(timed_out_run(), logs={"harness_stdout": "plain text\n"})
    assert report is not None and report["agent_activity"] is None
    assert any("harness_stdout" in item["name"] for item in report["output"])


def test_test_counts_are_left_out_when_the_runner_gives_none() -> None:
    run = failed_run(baseline_tests=suite_summary("baseline", passed=True, failed=0, ok=0))
    run["baseline_tests"].update(tests_passed=None, tests_failed=None, tests_errors=None)
    report = build_failure_report(run)
    assert report is not None
    row = next(r for r in report["comparisons"] if r["check"].startswith("Repository tests before"))
    assert row["actual"] == "passed (exit code 0)"
