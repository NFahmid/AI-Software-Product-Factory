"""Commit subjects per iteration (orchestrator/engineer/commit_summary.py)."""

from __future__ import annotations

from gtaf_factory.integrations.gitlab.service import build_commit_message
from gtaf_factory.orchestrator.engineer.commit_summary import commit_summary


def test_first_iteration_keeps_the_story_title() -> None:
    assert commit_summary("Show reading time", 1, ["[blocking] B1 x: y"]) == "Show reading time"


def test_a_review_correction_names_the_ids_it_answers() -> None:
    feedback = [
        "[criterion] AC2 (acceptance criterion 2) is not met: no test",
        "[blocking] B1 lib/a.dart:12: wrong format Fix: use dateConverter",
        "[blocking] B1 lib/a.dart:30: same issue again",
        "[test_gap] G1 (AC2): reading screen Test to add: widget test",
    ]
    assert commit_summary("Title", 2, feedback) == "address AC2, B1, G1 (iteration 2)"


def test_a_ci_correction_names_the_failed_checks() -> None:
    feedback = [
        "[ci_check] test [test] exit code 1 | output tail: boom",
        "[ci_check] analyze [lint]",
    ]
    assert commit_summary("Title", 2, feedback) == "fix CI failures: test, analyze (iteration 2)"


def test_unrecognised_feedback_still_gives_a_distinct_subject() -> None:
    assert commit_summary("Title", 3, ["free text", "[blocking] see above"]) == (
        "address review feedback (iteration 3)"
    )
    assert commit_summary("Title", 2, []) == "address review feedback (iteration 2)"


def test_many_ids_are_capped() -> None:
    feedback = [f"[blocking] B{i} f.py:1: x" for i in range(1, 10)]
    assert commit_summary("T", 2, feedback) == "address B1, B2, B3, B4, B5, B6 +3 (iteration 2)"


def test_the_subjects_of_three_iterations_differ() -> None:
    subjects = {
        build_commit_message("US-014", commit_summary("Show reading time", n, fb), "wf", None)[0]
        for n, fb in [
            (1, []),
            (2, ["[ci_check] test [test] failed"]),
            (3, ["[blocking] B1 a.py:1: x"]),
        ]
    }
    assert subjects == {
        "US-014: Show reading time",
        "US-014: fix CI failures: test (iteration 2)",
        "US-014: address B1 (iteration 3)",
    }
