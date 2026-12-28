"""The failure report for a workflow that stopped outside engineering and the CI checks.

The case that prompted it: CI passed (only an optional ``build`` check warned), then the review
could not clone the branch (``git clone`` exit 128). The card said "CI failed". The report must
name the review step, keep git's evidence, and list the optional warning as a warning.
"""

from __future__ import annotations

from rich.console import Console

from gtaf_factory.agents.engineer.failure_report import build_ci_failure_report
from gtaf_factory.cli.format import ASCII_GLYPHS
from gtaf_factory.cli.stage_failure import build_stage_failure_report, ci_summary, stage_of_state
from gtaf_factory.cli.ui.failure_card import render_failure_report
from gtaf_factory.cli.ui.theme import THEME
from gtaf_factory.integrations.gitlab.errors import NetworkError
from gtaf_factory.orchestrator.review.gitlab_diff import STDERR_TAIL_CHARS, _translate

CI_WITH_OPTIONAL_WARNING = {
    "iteration": 2,
    "status": "passed",
    "counts": {"total": 5, "passed": 4, "failed": 1},
    "checks": [
        {"name": "install", "status": "passed", "required": True},
        {"name": "test", "status": "passed", "required": True},
        {"name": "ui-consistency", "status": "passed", "required": True},
        {"name": "lint", "status": "passed", "required": False},
        {"name": "build", "status": "failed", "required": False, "exit_code": 1},
    ],
}

REVIEW_CONTEXT = {
    "step": "review",
    "iteration": 2,
    "failure_category": "DIFF_UNAVAILABLE",
    "reason": "TRANSIENT",
    "retryable": True,
    "attempts": 2,
    "last_valid_state": "WorkflowState.REVIEW_RUNNING",
    "diagnostics": {
        "gitlab_category": "NETWORK_ERROR",
        "command": ["git", "clone", "--no-tags", "https://gitlab.example/x.git", "repo"],
        "returncode": 128,
        "stderr": "Cloning into 'repo'...\nerror: RPC failed\nfatal: early EOF",
    },
}


def review_report() -> dict:
    return build_stage_failure_report(
        stage="review",
        category=None,
        message="the diff could not be retrieved: TRANSIENT: git clone failed (exit 128)",
        context=REVIEW_CONTEXT,
        workflow_id="wf",
        ci=CI_WITH_OPTIONAL_WARNING,
        code={"branch": "ai-factory/US-001-x", "commit": "74bf0368e7e633816c21"},
    )


def test_optional_check_warnings_are_not_a_ci_failure() -> None:
    assert build_ci_failure_report(CI_WITH_OPTIONAL_WARNING) is None


def test_a_required_check_that_failed_is_still_a_ci_failure() -> None:
    ci = {
        **CI_WITH_OPTIONAL_WARNING,
        "status": "failed",
        "checks": [{"name": "test", "status": "failed", "required": True, "exit_code": 1}],
    }
    report = build_ci_failure_report(ci)
    assert report is not None and report["kind"] == "ci"


def test_the_review_report_names_the_stage_and_keeps_the_evidence() -> None:
    report = review_report()

    assert report["kind"] == "stage" and report["stage_label"] == "Review"
    assert report["headline"].startswith("The workflow stopped in Review:")
    assert report["what"]["category"] == "DIFF_UNAVAILABLE"
    assert report["what"]["reason"] == "TRANSIENT"
    assert report["what"]["retryable"] is True and report["what"]["attempts"] == 2
    assert report["what"]["last_valid_state"] == "REVIEW_RUNNING"
    assert report["diagnostics"]["exit_code"] == 128
    assert report["diagnostics"]["command"].startswith("git clone")
    assert "early EOF" in report["diagnostics"]["error_output"]
    assert report["code"]["branch"] == "ai-factory/US-001-x"
    assert any("branch ai-factory/US-001-x" in s for s in report["next_steps"])


def test_earlier_stages_say_the_gate_passed_and_the_optional_check_only_warned() -> None:
    lines = ci_summary(CI_WITH_OPTIONAL_WARNING)

    assert lines[0] == "CI gate passed: all 3 required check(s) passed."
    assert "build" in lines[1] and "warning only" in lines[1]
    assert review_report()["earlier"] == lines


def test_a_head_mismatch_is_explained_as_a_moved_branch_not_a_network_problem() -> None:
    report = build_stage_failure_report(
        stage="review",
        category="DIFF_UNAVAILABLE",
        message="the remote branch head is abc, not def",
        context={"reason": "HEAD_MISMATCH", "retryable": False},
    )
    assert "pushed to it after the engineering run" in report["next_steps"][0]


def test_the_card_renders_the_stage_report() -> None:
    console = Console(width=120, record=True, color_system=None, theme=THEME)
    console.print(render_failure_report(review_report(), ASCII_GLYPHS))
    text = console.export_text()

    assert "Why this workflow failed" in text
    assert "Review" in text and "DIFF_UNAVAILABLE" in text
    assert "CI gate passed" in text and "early EOF" in text
    assert "Exit code" in text and "128" in text


def test_a_paused_stage_and_one_without_evidence_still_render() -> None:
    report = build_stage_failure_report(
        stage="merge_request", category="NETWORK_ERROR", message="", paused=True
    )
    console = Console(width=120, record=True, color_system=None, theme=THEME)
    console.print(render_failure_report(report, ASCII_GLYPHS))
    text = console.export_text()

    assert "Why this workflow paused" in text
    assert "No command output was stored" in text
    assert report["what"]["message"] == "no message was stored"


def test_a_state_maps_to_its_stage() -> None:
    assert stage_of_state("WorkflowState.PM_RUNNING") == "pm"
    assert stage_of_state("DESIGN_RUNNING") == "design"
    assert stage_of_state(None) is None and stage_of_state("NEW") is None


def test_the_diff_error_keeps_git_command_exit_code_and_the_end_of_stderr() -> None:
    long_stderr = "x" * (STDERR_TAIL_CHARS + 500) + "\nfatal: early EOF"
    error = NetworkError(
        "git clone failed (exit 128)",
        details={"command": ["git", "clone", "u", "r"], "returncode": 128, "stderr": long_stderr},
    )

    translated = _translate(error)

    assert translated.retryable is True
    assert translated.details["gitlab_category"] == "NETWORK_ERROR"
    assert translated.details["returncode"] == 128
    assert translated.details["command"] == ["git", "clone", "u", "r"]
    assert translated.details["stderr"].endswith("fatal: early EOF")
    assert len(translated.details["stderr"]) <= STDERR_TAIL_CHARS
