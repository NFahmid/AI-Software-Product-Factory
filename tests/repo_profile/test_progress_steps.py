"""What a front-end is told while the repository profile is made: each step and the model call.

The steps exist so nobody has to guess what a long wait is (cloning, measuring, a model call,
a check). The sink only watches: the profile that comes out is the same with or without one.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.factory_common.progress import ProgressSink
from gtaf_factory.integrations.gitlab.errors import RepositoryNotFoundError
from tests.fakes.llm_provider import FakeLLMProvider
from tests.repo_profile.support import Env, analysis_json, make_workflow


class Recorder(ProgressSink):
    """Everything the service reports, in order."""

    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []

    def attempt_started(
        self, stage: str, attempt: int, max_attempts: int, model: str | None
    ) -> None:
        self.events.append(("attempt_started", stage, attempt, max_attempts))

    def attempt_failed(self, stage: str, attempt: int, max_attempts: int, reason: str) -> None:
        self.events.append(("attempt_failed", stage, attempt, max_attempts))

    def token(self, text: str) -> None:
        self.events.append(("token",))

    def step_started(self, stage: str, text: str) -> None:
        self.events.append(("started", stage, text))

    def step_finished(self, stage: str, result: str | None = None, *, ok: bool = True) -> None:
        self.events.append(("finished", stage, result, ok))

    def started(self) -> list[str]:
        return [e[2] for e in self.events if e[0] == "started"]

    def results(self) -> list[tuple[str | None, bool]]:
        return [(e[2], e[3]) for e in self.events if e[0] == "finished"]


def test_a_first_run_reports_each_step_and_the_model_call_in_order(db: Session, env: Env) -> None:
    sink = Recorder()
    workflow = make_workflow(db)

    ref = env.service(
        db, FakeLLMProvider(responses=[analysis_json()]), progress=sink
    ).ensure_profile(workflow.workflow_id)

    assert ref is not None
    sha = env.head()[:8]
    started = sink.started()
    assert [text.split(" ")[0] for text in started] == [
        "Verifying",
        "Reading",
        "Looking",
        "Cloning",
        "Measuring",
        "Checking",
        "Checking",
        "Saving",
    ]
    assert started[1] == "Reading the latest commit of 'main' on GitLab"
    assert started[2] == f"Looking for a stored profile of {ref.project_path} at {sha}"
    assert started[3].startswith(f"Cloning {ref.project_path} (branch 'main'")
    # The results say what each step found, not just that it ended.
    results = dict(zip(started, sink.results(), strict=True))
    assert results[started[0]] == (f"{ref.project_path}, base branch 'main'", True)
    assert results[started[1]] == (sha, True)
    assert results[started[2]] == ("none stored: a new profile has to be made", True)
    assert results[started[3]] == (f"commit {sha}", True)
    measured = results[started[4]][0] or ""
    assert "paths in the file tree" in measured and "languages:" in measured
    assert (results[started[5]][0] or "").startswith("no: the model has to analyse")
    assert "2 features, 0 without evidence" in (results[started[6]][0] or "")
    assert (results[started[7]][0] or "").startswith("profile ")
    # The model call sits between the checks before it and the checks after it.
    position = next(i for i, e in enumerate(sink.events) if e[0] == "attempt_started")
    before = [e for e in sink.events[:position] if e[0] == "finished"][-1]
    after = next(e for e in sink.events[position:] if e[0] == "started")
    assert (before[2] or "").startswith("no: the model has to analyse")
    assert after[2].startswith("Checking the model's claims")
    attempts = [e for e in sink.events if e[0] == "attempt_started"]
    assert attempts == [("attempt_started", "repo_profile", 1, 3)]
    assert ("token",) in sink.events  # the answer streams, so a front-end can see it arrive


def test_a_stored_profile_is_reported_as_reused_with_no_clone_and_no_model_call(
    db: Session, env: Env
) -> None:
    first, second = make_workflow(db), make_workflow(db)
    env.service(db, FakeLLMProvider(responses=[analysis_json()])).ensure_profile(first.workflow_id)
    sink = Recorder()

    ref = env.service(db, FakeLLMProvider(responses=[]), progress=sink).ensure_profile(
        second.workflow_id
    )

    assert ref is not None and ref.reused
    assert [t.split(" ")[0] for t in sink.started()] == ["Verifying", "Reading", "Looking"]
    last_result = sink.results()[-1][0] or ""
    assert last_result.startswith("found profile ") and "reusing it, no model call" in last_result
    assert not any(e[0] == "attempt_started" for e in sink.events)


def test_a_rejected_answer_is_reported_and_the_next_attempt_follows(db: Session, env: Env) -> None:
    sink = Recorder()
    workflow = make_workflow(db)
    fake = FakeLLMProvider(responses=["this is not json", analysis_json()])

    ref = env.service(db, fake, progress=sink).ensure_profile(workflow.workflow_id)

    assert ref is not None
    model_events = [e for e in sink.events if e[0] in ("attempt_started", "attempt_failed")]
    assert model_events == [
        ("attempt_started", "repo_profile", 1, 3),
        ("attempt_failed", "repo_profile", 1, 3),
        ("attempt_started", "repo_profile", 2, 3),
    ]


def test_a_failing_step_is_reported_as_failed_and_the_step_still_ends_as_before(
    db: Session, env: Env
) -> None:
    class Broken:
        def verify_repository(self, *_a: Any, **_k: Any) -> Any:
            raise RepositoryNotFoundError("project not found")

    sink = Recorder()
    workflow = make_workflow(db)

    ref = env.service(
        db, FakeLLMProvider(responses=[analysis_json()]), gitlab=Broken(), progress=sink
    ).ensure_profile(workflow.workflow_id)

    assert ref is None  # an advisory step: it returns nothing, as it always did
    [(result, ok)] = sink.results()
    assert ok is False and "project not found" in (result or "")


def test_a_sink_that_breaks_changes_nothing(db: Session, env: Env) -> None:
    class Breaks(ProgressSink):
        def step_started(self, stage: str, text: str) -> None:
            raise RuntimeError("the display crashed")

        def step_finished(self, stage: str, result: str | None = None, *, ok: bool = True) -> None:
            raise RuntimeError("the display crashed")

    workflow = make_workflow(db)

    ref = env.service(
        db, FakeLLMProvider(responses=[analysis_json()]), progress=Breaks()
    ).ensure_profile(workflow.workflow_id)

    assert ref is not None and len(ref.content.analysis.features) == 2


def test_onboarding_reports_the_stack_check_and_the_check_list(db: Session, env: Env) -> None:
    sink = Recorder()
    workflow = make_workflow(db)

    env.service(db, FakeLLMProvider(responses=[analysis_json()]), progress=sink).onboard(
        workflow.workflow_id
    )

    started = sink.started()
    stack = next(t for t in started if t.startswith("Checking that the sandbox can build and test"))
    assert "Python" in stack
    drafting = next(t for t in started if t.startswith("Drafting the CI check list for"))
    assert "command(s) found in the repository" in drafting
    outcomes = dict(zip(started, sink.results(), strict=True))
    assert (outcomes[stack][0] or "").startswith("supported:")
    assert outcomes[drafting] == ("draft ready", True)
