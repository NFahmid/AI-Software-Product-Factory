"""The cross-field and referential rules of the Reviewer validator, one test per rule.

Pure: the rules run on a review content dict and a ``ReviewContext`` (three acceptance criteria,
the changed files ``app.py`` and ``test_app.py``, the CI checks ``lint`` and ``test``).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from gtaf_factory.agents.reviewer import (
    GuardrailCode,
    check_artefact_citations,
    check_review_consistency,
    check_review_guardrails,
)
from tests.review.support import (
    changes_required_findings,
    concern,
    findings,
    gap,
    issue,
    met,
    not_met,
    pure_context,
)

CONTEXT = pure_context()  # AC1..AC3, files app.py / test_app.py ... see support.pure_context


def consistency(content: dict[str, Any], context=CONTEXT) -> list[tuple[str, str]]:
    return [(v.code.value, v.path) for v in check_review_consistency(content, context)]


def codes(content: dict[str, Any], **ci: Any) -> set[str]:
    found = check_review_guardrails(content, **{"ci_passed": True, **ci})
    return {v.code.value for v in found}


def with_files(*paths: str):
    from gtaf_factory.agents.reviewer import DiffFileInput, DiffInput

    return pure_context(
        diff=DiffInput("b" * 40, "a" * 40, [DiffFileInput(p, "modified", 1, 0) for p in paths])
    )


# ----- a consistent review ----------------------------------------------------------------------


def test_a_consistent_review_passes_every_check() -> None:
    for content in (findings(), changes_required_findings()):
        assert consistency(content) == []
        assert codes(content) == set()


def test_a_fully_populated_review_passes() -> None:
    content = changes_required_findings(
        non_blocking_issues=[issue("N1", category="maintainability", severity="low")],
        test_gaps=[gap("T1"), gap("T2", criterion_id=None, blocking=False)],
        security_concerns=[concern("S1", blocking=False)],
    )

    assert consistency(content) == []


# ----- criteria coverage -------------------------------------------------------------------------


def test_a_criterion_with_no_entry_is_rejected() -> None:
    content = findings(criteria_results=[met(1), met(2)])

    assert consistency(content) == [("criterion_missing", "criteria_results")]
    message = check_review_consistency(content, CONTEXT)[0].message
    assert "AC3" in message and "exactly one entry" in message


def test_a_duplicate_criterion_is_rejected() -> None:
    content = findings(criteria_results=[met(1), met(2), met(2), met(3)])

    assert consistency(content) == [("criterion_duplicate", "criteria_results")]
    assert "AC2 has 2 entries" in check_review_consistency(content, CONTEXT)[0].message


def test_an_unknown_criterion_is_rejected_and_the_real_one_is_still_missing() -> None:
    content = findings(criteria_results=[met(1), met(2), met(4)])

    assert sorted(code for code, _ in consistency(content)) == [
        "criterion_missing",
        "criterion_unknown",
    ]


def test_every_problem_is_reported_in_one_pass() -> None:
    content = findings(criteria_results=[met(1), met(1), met(7)])

    assert {c for c, _ in consistency(content)} == {
        "criterion_missing",
        "criterion_duplicate",
        "criterion_unknown",
    }


def test_coverage_follows_the_story_not_a_fixed_number() -> None:
    from tests.review.support import CRITERIA

    two = pure_context(story={"story_id": "US-001", "acceptance_criteria": CRITERIA[:2]})

    assert consistency(findings(criteria_results=[met(1), met(2)]), two) == []
    assert ("criterion_unknown", "criteria_results") in consistency(findings(), two)


# ----- passed ------------------------------------------------------------------------------------


def test_passed_with_an_unmet_criterion_is_rejected() -> None:
    content = findings("passed", criteria_results=[met(1), met(2), not_met(3)])

    assert codes(content) == {"passed_with_unmet_criterion"}
    assert "AC3" in check_review_guardrails(content, ci_passed=True)[0].message


def test_passed_with_a_blocking_issue_is_rejected() -> None:
    assert codes(findings("passed", blocking_issues=[issue("B1")])) == {
        "passed_with_blocking_issues"
    }


def test_passed_with_a_blocking_security_concern_is_rejected() -> None:
    content = findings("passed", security_concerns=[concern("S1", blocking=True)])

    assert codes(content) == {"passed_with_blocking_finding"}
    assert (
        "blocking security concern" in check_review_guardrails(content, ci_passed=True)[0].message
    )


def test_passed_with_a_blocking_test_gap_is_rejected() -> None:
    assert codes(findings("passed", test_gaps=[gap("T1", blocking=True)])) == {
        "passed_with_blocking_finding"
    }


def test_passed_with_only_non_blocking_findings_is_accepted() -> None:
    content = findings(
        "passed",
        non_blocking_issues=[issue("N1", category="maintainability", severity="low")],
        test_gaps=[gap("T1", blocking=False)],
        security_concerns=[concern("S1", blocking=False)],
    )

    assert codes(content) == set() and consistency(content) == []


def test_day_1_guardrails_still_hold_next_to_the_new_ones() -> None:
    content = findings(
        "passed",
        criteria_results=[met(1), met(2), not_met(3)],
        blocking_issues=[issue("B1")],
    )

    found = codes(content, ci_passed=False, ci_failed_required=["test"])

    assert found == {
        "passed_with_blocking_issues",
        "passed_with_unmet_criterion",
        "passed_with_ci_not_passed",
    }


# ----- changes_required / failed need something actionable ----------------------------------------


@pytest.mark.parametrize("decision", ["changes_required", "failed"])
def test_a_negative_decision_with_nothing_actionable_is_rejected(decision: str) -> None:
    content = findings(
        decision,
        non_blocking_issues=[issue("N1", category="maintainability", severity="low")],
        test_gaps=[gap("T1", blocking=False)],
        security_concerns=[concern("S1", blocking=False)],
    )

    assert codes(content) == {"blocking_issue_missing"}
    message = check_review_guardrails(content, ci_passed=True)[0].message
    assert "nothing for the Engineering Agent to act on" in message


def test_any_one_blocking_finding_makes_changes_required_actionable():
    for actionable in [
        {"blocking_issues": [issue("B1")]},
        {"criteria_results": [met(1), met(2), not_met(3)]},
        {"test_gaps": [gap("T1", blocking=True)]},
        {"security_concerns": [concern("S1", blocking=True)]},
    ]:
        assert codes(findings("changes_required", **actionable)) == set()


# ----- references exist in the review context -----------------------------------------------------


def test_evidence_must_name_a_changed_file_or_a_ci_check() -> None:
    ok = findings(
        criteria_results=[
            {
                **met(1),
                "evidence_refs": [
                    "app.py:12-20",
                    "test_app.py",
                    "lint",
                    "test",
                    "test_app.py:test_reschedule_rejects_past",  # path:symbol names the file too
                ],
            },
            met(2),
            met(3),
        ]
    )
    bad_file = findings(
        criteria_results=[{**met(1), "evidence_refs": ["models.py:3"]}, met(2), met(3)]
    )
    bad_check = findings(criteria_results=[{**met(1), "evidence_refs": ["build"]}, met(2), met(3)])
    bad_path = findings(
        criteria_results=[{**met(1), "evidence_refs": ["src/app.py:12"]}, met(2), met(3)]
    )

    assert consistency(ok) == []
    for bad in (bad_file, bad_check, bad_path):
        assert [p for _c, p in consistency(bad)] == ["criteria_results[0].evidence_refs"]
        assert consistency(bad)[0][0] == "unknown_reference"
    message = check_review_consistency(bad_file, CONTEXT)[0].message
    assert "models.py:3" in message and "app.py" in message and "lint" in message


def test_a_met_criterion_needs_evidence_but_an_unmet_one_may_have_none() -> None:
    no_evidence = findings(criteria_results=[{**met(1), "evidence_refs": []}, met(2), met(3)])

    assert consistency(no_evidence) == [("evidence_missing", "criteria_results[0].evidence_refs")]
    assert consistency(changes_required_findings()) == []  # not_met(3) cites nothing


@pytest.mark.parametrize(
    ("field", "entry"),
    [
        ("blocking_issues", issue("B1", location="ghost.py:4")),
        ("non_blocking_issues", issue("N1", location="ghost.py")),
        ("security_concerns", concern("S1", location="ghost.py:1")),
    ],
)
def test_a_location_must_be_a_changed_file(field: str, entry: dict) -> None:
    content = findings()
    content[field] = [entry]

    assert consistency(content) == [("unknown_reference", f"{field}[0].location")]
    assert "ghost.py" in check_review_consistency(content, CONTEXT)[0].message


def test_a_location_may_be_a_file_with_a_line_or_range_or_absent() -> None:
    content = findings(
        non_blocking_issues=[
            issue("N1", location="app.py"),
            issue("N2", location="test_app.py:7-9"),
            issue("N3", location=None),
        ]
    )

    assert consistency(content) == []


def test_a_location_cannot_be_a_ci_check_name() -> None:
    assert consistency(findings(non_blocking_issues=[issue("N1", location="lint")])) == [
        ("unknown_reference", "non_blocking_issues[0].location")
    ]


def test_a_test_gap_must_name_a_criterion_of_the_story() -> None:
    content = findings(test_gaps=[gap("T1", criterion_id="AC9", blocking=False)])

    assert consistency(content) == [("unknown_reference", "test_gaps[0].criterion_id")]


def test_references_are_checked_against_this_diff_not_a_fixed_list() -> None:
    other = with_files("lib/other.py")
    content = findings(non_blocking_issues=[issue("N1", location="app.py")])

    assert consistency(content, CONTEXT) == []
    assert consistency(content, other) != []


# ----- unique ids ---------------------------------------------------------------------------------


def test_issue_ids_must_be_unique_across_all_findings() -> None:
    content = changes_required_findings(
        non_blocking_issues=[issue("B1", category="maintainability", severity="low")],
        test_gaps=[gap("B1")],
    )

    found = consistency(content)

    assert found == [("duplicate_id", "id")]
    assert "'B1' is used 3 times" in check_review_consistency(content, CONTEXT)[0].message


def test_distinct_ids_pass() -> None:
    content = changes_required_findings(
        non_blocking_issues=[issue("N1", category="maintainability", severity="low")],
        test_gaps=[gap("T1")],
        security_concerns=[concern("S1")],
    )

    assert consistency(content) == []


# ----- artefact citations -------------------------------------------------------------------------


def test_the_model_may_not_cite_an_artefact_outside_the_context() -> None:
    stray = {"source_story_id": str(uuid.uuid4())}
    found = check_artefact_citations({**findings(), **stray}, CONTEXT)

    assert [(v.code, v.path) for v in found] == [
        (GuardrailCode.UNKNOWN_REFERENCE, "source_story_id")
    ]
    assert "not an artefact of this review" in found[0].message


def test_citing_an_artefact_of_the_context_or_nothing_is_fine() -> None:
    real = {"source_engineering_run_id": CONTEXT.engineering_run_id}

    assert check_artefact_citations({**findings(), **real}, CONTEXT) == []
    assert check_artefact_citations(findings(), CONTEXT) == []
