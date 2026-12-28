"""``/failure``: the complete report of why a workflow failed, shown from what the run stored, and
printed once when a delivery run fails."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy.orm import Session

from gtaf_factory.cli.commands import COMMANDS, run_command
from gtaf_factory.cli.delivery import DeliveryRunner
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from tests.agents.engineer.test_failure_report import failed_run
from tests.cli.support import ENTER
from tests.review_loop.support import make_loop_env, review_passed


def store_run(db: Session, loop, **overrides) -> None:  # type: ignore[no-untyped-def]
    ArtefactService(db).create(
        workflow_id=loop.workflow_id,
        type=ArtefactType.ENGINEERING_RUN,
        content=failed_run(**overrides),
        produced_by="engineer",
    )
    ArtefactService(db).create(
        workflow_id=loop.workflow_id,
        type=ArtefactType.CODE_EXECUTION_RESULT,
        content={
            "run_id": "eng-abc",
            "logs": {"post_run_tests": "FAILED tests/test_app.py::test_a\nAssertionError: 1 != 2"},
        },
        produced_by="engineer",
    )
    db.commit()  # the test session drops what is not committed, as a real one does on close


def test_the_failure_command_is_listed() -> None:
    assert "/failure" in [name for name, _ in COMMANDS]


def test_the_report_answers_what_was_expected_what_was_found_and_why(
    tmp_path: Path, db: Session, make_ctx, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    store_run(db, loop)

    run_command(make_ctx(ENTER), f"/failure {str(loop.workflow_id)[:8]}")

    shown = terminal.output
    assert "Why this workflow failed" in shown
    assert "Engineering failed at" in shown
    # what it expected, and what happened
    assert "no more failures than the baseline" in shown
    assert "the tests failed after the change" in shown
    # expected against found, with the difference in numbers
    assert "Expected against found" in shown and "Repository tests after the" in shown  # (wraps)
    assert "Tests failing: 0 before the agent, 3 after." in shown
    # how far it got, the output, the traceback, and what to do
    assert "How far the run got" in shown and "not reached" in shown
    assert "AssertionError: 1 != 2" in shown
    assert "Traceback (most recent call last):" in shown and "RunFailure: boom" in shown
    assert "What to do next" in shown and "Evidence" in shown
    assert "resumed 0 of 10 allowed time(s); 10 left" in shown


def test_a_workflow_that_did_not_fail_says_so(
    tmp_path: Path, db: Session, make_ctx, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    run_command(make_ctx(ENTER), f"/failure {str(loop.workflow_id)[:8]}")
    assert "Nothing failed in this workflow" in terminal.output
    run_command(make_ctx(), "/failure")
    assert "Usage: /failure <id>" in terminal.output


def test_a_failing_ci_check_is_explained_with_its_output(
    tmp_path: Path, db: Session, make_ctx, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    ArtefactService(db).create(
        workflow_id=loop.workflow_id,
        type=ArtefactType.ENGINEERING_RUN,
        content=failed_run(status="SUCCEEDED"),
        produced_by="engineer",
    )
    ArtefactService(db).create(
        workflow_id=loop.workflow_id,
        type=ArtefactType.CI_RESULT,
        content={
            "iteration": 1,
            "status": "failed",
            "counts": {"total": 2, "passed": 1, "failed": 1, "skipped": 0},
            "checks": [
                {
                    "name": "unit",
                    "status": "failed",
                    "required": True,
                    "exit_code": 1,
                    "stdout": {"text": "1 failed, 4 passed"},
                }
            ],
        },
        produced_by="ci",
    )
    db.commit()

    run_command(make_ctx(ENTER), f"/failure {str(loop.workflow_id)[:8]}")

    shown = terminal.output
    assert "CI failed: 1 of 2 check(s) did not pass" in shown
    assert "status passed, exit code 0" in shown and "status failed, exit code 1" in shown
    assert "1 failed, 4 passed" in shown


def test_a_delivery_run_explains_its_failure_once(
    tmp_path: Path, db: Session, make_ctx, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    store_run(db, loop)
    runner = DeliveryRunner(make_ctx(), driver=None)

    runner._show_failure(loop.workflow_id)  # noqa: SLF001
    runner._show_failure(loop.workflow_id)  # noqa: SLF001 - the second call stays silent

    assert terminal.output.count("Why this workflow failed") == 1


def test_a_runner_that_gives_no_counts_is_not_shown_as_unknown_counts() -> None:
    from gtaf_factory.cli.ui.stage_cards import _tests

    flutter = {"passed": True, "exit_code": 0, "duration_seconds": 60.8}
    pytest_run = {"passed": True, "exit_code": 0, "tests_passed": 12, "tests_failed": 0}

    assert _tests(flutter) == "pass (exit 0, 60.8s)"
    assert "12 passed, 0 failed" in _tests(pytest_run)
