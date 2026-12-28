"""What a front-end is told while the PM stage runs: what the agent reads, each check, the saving.

Only what is done is reported, and never the request's own words (the line is shown in a live panel
and the request can be in any script).
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.factory_common.progress import ProgressSink
from gtaf_factory.orchestrator.pm.exceptions import PMGenerationFailedError
from tests.test_pm_agent_service import (
    invalid_pm_response_missing_field,
    valid_pm_response,
)
from tests.test_streaming_equivalence import db as db  # noqa: F401
from tests.test_streaming_equivalence import fake, run_pm


class Steps(ProgressSink):
    def __init__(self) -> None:
        self.started: list[str] = []
        self.finished: list[tuple[str | None, bool]] = []
        self.events: list[str] = []

    def attempt_started(self, stage: str, attempt: int, max_attempts: int, model: str | None):
        self.events.append(f"attempt {attempt}")

    def step_started(self, stage: str, text: str) -> None:
        assert stage == "pm"
        self.started.append(text)
        self.events.append("start")

    def step_finished(self, stage: str, result: str | None = None, *, ok: bool = True) -> None:
        self.finished.append((result, ok))
        self.events.append("finish")


def test_a_run_reports_what_the_agent_reads_each_check_and_the_saving(db: Session) -> None:
    sink = Steps()

    run_pm(
        db,
        sink,
        fake([invalid_pm_response_missing_field(), valid_pm_response()], streaming=True),
    )

    assert [t.split(":")[0] for t in sink.started] == [
        "Preparing what the PM Agent will read",
        "Checking the answer of attempt 1",
        "Checking the answer of attempt 2",
        "Saving the opportunity and the user story",
    ]
    reads, first_check, second_check, saving = sink.finished
    assert reads[1] is True
    assert (reads[0] or "").startswith("your request (")
    assert "no repository profile" in (reads[0] or "")
    assert first_check[1] is False and "acceptance_criteria" in (first_check[0] or "")
    assert second_check[1] is True and (second_check[0] or "").startswith("accepted: ")
    assert "acceptance criteria" in (second_check[0] or "")
    assert saving[1] is True and (saving[0] or "").endswith("saved")


def test_each_model_call_sits_between_the_steps_around_it(db: Session) -> None:
    sink = Steps()

    run_pm(
        db,
        sink,
        fake([invalid_pm_response_missing_field(), valid_pm_response()], streaming=True),
    )

    assert sink.events == [
        "start",  # preparing the input
        "finish",
        "attempt 1",  # the model answers
        "start",  # checking the answer: rejected
        "finish",
        "attempt 2",
        "start",  # checking the answer: accepted
        "finish",
        "start",  # saving
        "finish",
    ]


def test_when_every_attempt_fails_no_saving_step_is_reported(db: Session) -> None:
    sink = Steps()
    bad = invalid_pm_response_missing_field()

    with pytest.raises(PMGenerationFailedError):
        run_pm(db, sink, fake([bad, bad, bad], streaming=True))

    assert not any(t.startswith("Saving") for t in sink.started)
    checks = [ok for (_, ok) in sink.finished[1:]]
    assert checks == [False, False, False]


def test_the_requests_own_words_are_never_quoted(db: Session) -> None:
    sink = Steps()

    run_pm(db, sink, fake([valid_pm_response()], streaming=True))

    shown: list[Any] = [*sink.started, *(r for (r, _) in sink.finished)]
    text = " ".join(str(s) for s in shown)
    assert "streak progress" not in text and "Users miss" not in text
