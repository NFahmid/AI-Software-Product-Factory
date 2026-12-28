"""Strict evidence for "met" verdicts (agents/reviewer/validator.py, Phase 0).

The audit of six Flutter merge requests found "met" verdicts backed by a CI check name alone, and a
review claiming tests that did not exist. A "met" must now cite changed code (not only a check
name), and a cited line must exist in the file after the change.
"""

from __future__ import annotations

from typing import Any

from gtaf_factory.agents.reviewer import GuardrailCode, check_review_consistency
from gtaf_factory.agents.reviewer.context import ChangedFileText
from tests.review.support import findings, met, pure_context

APP = "".join(f"line {i}\n" for i in range(1, 21))  # app.py has 20 lines after the change
CONTEXT = pure_context(
    full_files=(ChangedFileText("app.py", APP), ChangedFileText("test_app.py", "t\n")),
)


def _codes(content: dict[str, Any], *, strict: bool = True) -> list[str]:
    return [
        v.code.value for v in check_review_consistency(content, CONTEXT, strict_evidence=strict)
    ]


def test_met_with_a_file_and_a_check_is_accepted() -> None:
    assert _codes(findings()) == []


def test_met_on_check_names_alone_is_rejected() -> None:
    content = findings(
        criteria_results=[met(1), {**met(2), "evidence_refs": ["test", "lint"]}, met(3)]
    )
    assert _codes(content) == [GuardrailCode.EVIDENCE_CHECK_ONLY.value]
    message = check_review_consistency(content, CONTEXT)[0].message
    assert "AC2" in message and "check names alone" in message


def test_a_line_past_the_end_of_the_file_is_rejected() -> None:
    content = findings(criteria_results=[met(1), met(2, ref="app.py:57"), met(3)])
    assert _codes(content) == [GuardrailCode.LINE_OUT_OF_RANGE.value]
    assert "20 lines" in check_review_consistency(content, CONTEXT)[0].message


def test_a_range_must_be_inside_the_file_and_in_order() -> None:
    assert _codes(findings(criteria_results=[met(1, ref="app.py:15-20"), met(2), met(3)])) == []
    assert _codes(findings(criteria_results=[met(1, ref="app.py:15-25"), met(2), met(3)])) == [
        GuardrailCode.LINE_OUT_OF_RANGE.value
    ]
    assert _codes(findings(criteria_results=[met(1, ref="app.py:9-3"), met(2), met(3)])) == [
        GuardrailCode.LINE_OUT_OF_RANGE.value
    ]


def test_a_symbol_reference_is_not_line_checked() -> None:
    content = findings(criteria_results=[met(1, ref="app.py:reschedule"), met(2), met(3)])
    assert _codes(content) == []


def test_a_truncated_file_is_not_line_checked() -> None:
    context = pure_context(full_files=(ChangedFileText("app.py", "x\n", truncated=True),))
    content = findings(criteria_results=[met(1, ref="app.py:500"), met(2), met(3)])
    assert check_review_consistency(content, context) == []


def test_strict_evidence_can_be_turned_off() -> None:
    content = findings(criteria_results=[{**met(1), "evidence_refs": ["test"]}, met(2), met(3)])
    assert _codes(content, strict=False) == []
