"""The Reviewer says what it is doing: fetching, asking the model, checking the answer, saving."""

from __future__ import annotations

from sqlalchemy.orm import Session

from gtaf_factory.factory_common.progress import ProgressSink
from tests.review.support import (
    ReviewWorld,
    changes_required_findings,
    dumps,
    findings,
)


class Recorder(ProgressSink):
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    def attempt_started(self, stage, attempt, max_attempts, model):  # type: ignore[no-untyped-def]
        self.calls.append(("attempt", str(attempt)))

    def attempt_failed(self, stage, attempt, max_attempts, reason):  # type: ignore[no-untyped-def]
        self.calls.append(("failed", str(attempt), reason))

    def step_started(self, stage: str, text: str) -> None:
        self.calls.append(("start", stage, text))

    def step_finished(self, stage: str, result: str | None = None, *, ok: bool = True) -> None:
        self.calls.append(("end", stage, result or "", "ok" if ok else "failed"))


def test_the_review_reports_fetching_asking_checking_and_saving(db: Session) -> None:
    world = ReviewWorld(db)
    service, _, _ = world.service([dumps(findings("passed"))])
    recorder = Recorder()
    service._progress = recorder  # noqa: SLF001 - the world builds the service without a sink

    service.run(world.workflow_id)

    kinds = [c[0] for c in recorder.calls]
    assert kinds == ["start", "end", "attempt", "start", "end", "start", "end"]
    fetch, _, _, check, _, save, _ = recorder.calls
    assert fetch[2].startswith("Fetching the change from GitLab")
    assert check[2].startswith("Checking the Reviewer's answer of attempt 1")
    assert save[2] == "Saving the review and its verdict"
    assert all(c[1] == "review" for c in recorder.calls if c[0] in ("start", "end"))


def test_what_the_reviewer_was_given_is_counted_in_the_fetch_result(db: Session) -> None:
    world = ReviewWorld(db)
    service, _, _ = world.service([dumps(findings("passed"))])
    recorder = Recorder()
    service._progress = recorder  # noqa: SLF001

    service.run(world.workflow_id)

    fetched = recorder.calls[1]
    assert fetched[0] == "end" and "changed file(s)" in fetched[2] and fetched[3] == "ok"


def test_the_verdict_is_in_the_result_of_the_check(db: Session) -> None:
    world = ReviewWorld(db)
    service, _, _ = world.service([dumps(changes_required_findings())])
    recorder = Recorder()
    service._progress = recorder  # noqa: SLF001

    service.run(world.workflow_id)

    verdicts = [c[2] for c in recorder.calls if c[0] == "end" and "blocking" in c[2]]
    assert verdicts == ["changes_required: 1 defect blocking, 0 non-blocking issue(s)"]


def test_a_rejected_answer_ends_its_check_step_as_failed_with_the_reason(db: Session) -> None:
    world = ReviewWorld(db)
    service, _, _ = world.service(["this is not json", dumps(findings("passed"))])
    recorder = Recorder()
    service._progress = recorder  # noqa: SLF001

    service.run(world.workflow_id)

    failed = [c for c in recorder.calls if c[0] == "end" and c[3] == "failed"]
    assert len(failed) == 1 and failed[0][2]
    checks = [c for c in recorder.calls if c[0] == "start" and c[2].startswith("Checking")]
    assert [c[2].split(":")[0] for c in checks] == [
        "Checking the Reviewer's answer of attempt 1",
        "Checking the Reviewer's answer of attempt 2",
    ]
