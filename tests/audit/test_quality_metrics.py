"""Quality metrics from stored artefacts (WS7): ``gtaf_factory.orchestrator.audit.quality_metrics``."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import typer

from gtaf_factory.cli.quality import parse_defect, parse_since
from gtaf_factory.database.models.artefact import ArtefactType as T
from gtaf_factory.orchestrator.audit.quality_metrics import (
    metrics_from_rows,
    render_summary,
    summarise,
    verified_met,
)
from gtaf_factory.schemas import ARTEFACT_SCHEMAS
from gtaf_factory.schemas.human_feedback import HumanFeedbackArtefact

NOW = datetime(2026, 11, 1, tzinfo=UTC)


def _at(minutes: int) -> datetime:
    return NOW + timedelta(minutes=minutes)


ROWS = [
    (
        T.USER_STORY,
        {"grounding": {"unverified_names": ["Event.hijriYear"], "conflicts": []}},
        _at(0),
    ),
    (T.ENGINEERING_RUN, {"iteration": 1}, _at(1)),
    (T.ENGINEERING_RUN, {"iteration": 2}, _at(5)),
    (T.CI_RESULT, {"ui_findings": [{"rule": "DH-01"}]}, _at(2)),
    (
        T.CI_RESULT,
        {
            "ui_findings": [
                {"rule": "TD-01"},
                {"rule": "RT-10"},
                {"rule": "DH-01"},
                {"rule": "DH-02"},
            ]
        },
        _at(6),
    ),
    (
        T.REVIEW_REPORT,
        {
            "decision": "passed",
            "criteria_results": [
                {"verdict": "met", "evidence_refs": ["test"]},  # a CI check name only
                {"verdict": "met", "evidence_refs": ["lib/a.dart:10", "test/a_test.dart:5"]},
                {"verdict": "met", "evidence_refs": ["lib/a.dart"]},  # no line, no test
                {"verdict": "not_met", "evidence_refs": []},
            ],
        },
        _at(7),
    ),
    (
        T.HUMAN_FEEDBACK,
        {
            "verdict": "changes_requested",
            "defects": [
                {"stage": "tests", "summary": "passes on the old code"},
                {"stage": "engineering", "summary": "note lost on kill"},
            ],
        },
        _at(9),
    ),
]


def test_metrics_come_from_the_latest_ci_result_and_review() -> None:
    q = metrics_from_rows("wf-1", ROWS)
    assert q.iterations == 2
    assert q.findings_by_prefix == {"DH": 2, "RT": 1, "TD": 1}
    assert (q.undeclared_changes, q.non_discriminating_tests, q.diff_noise_files) == (1, 1, 1)
    assert (q.met_verdicts, q.met_with_verified_evidence) == (3, 1)
    assert q.verified_evidence_share == pytest.approx(1 / 3)
    assert q.grounding_unknowns == 1
    assert q.escaped_defects == 2 and q.escaped_by_stage == {"engineering": 1, "tests": 1}
    assert q.human_verdict == "changes_requested" and q.review_decision == "passed"


def test_verified_evidence_needs_a_code_line_and_a_test() -> None:
    assert verified_met(["src/app.py:12-20", "tests/test_app.py"])
    assert not verified_met(["test", "lint"])
    assert not verified_met(["src/app.py:12"])
    assert not verified_met(["tests/test_app.py:3"])


def test_the_summary_and_report() -> None:
    empty = metrics_from_rows("wf-2", [(T.ENGINEERING_RUN, {"iteration": 1}, NOW)])
    summary = summarise([metrics_from_rows("wf-1", ROWS), empty])
    assert summary.workflows == 2 and summary.reviewed == 1 and summary.mean_iterations == 1.5
    assert summary.escaped_defects == 2 and summary.with_feedback == 1
    report = render_summary(summary)
    assert "Undeclared behaviour changes found (TD-02, RT-10): 1" in report
    assert "| wf-1 | 2 |" in report and "| wf-2 | 1 |" in report
    assert summarise([]).workflows == 0


def test_cli_parsing_and_the_feedback_schema() -> None:
    assert parse_since("30d") == timedelta(days=30) and parse_since("2w") == timedelta(weeks=2)
    with pytest.raises(typer.BadParameter):
        parse_since("soon")
    assert parse_defect("tests:passes on base") == {
        "stage": "tests",
        "summary": "passes on base",
        "severity": "major",
    }
    assert parse_defect("spinner forever")["stage"] == "unknown"
    assert ARTEFACT_SCHEMAS[T.HUMAN_FEEDBACK] is HumanFeedbackArtefact
    HumanFeedbackArtefact.model_validate(
        {
            "schema_version": "human-feedback/1",
            "workflow_id": "x",
            "actor": "alex",
            "verdict": "merged_with_fixes",
            "defects": [{"summary": "a11y label missing", "stage": "review"}],
        }
    )
