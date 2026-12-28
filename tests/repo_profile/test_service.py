"""RepoProfileService: cache by commit SHA, read-only access, audit trail, advisory failures.

Real database (rolled-back transaction), real git on a local bare remote, scripted language model.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.agent_execution import AgentExecution, AgentExecutionStatus
from gtaf_factory.database.models.audit_event import AuditEvent, AuditEventType
from gtaf_factory.database.models.repo_profile import RepoProfile
from gtaf_factory.integrations.gitlab.errors import RepositoryNotFoundError
from gtaf_factory.orchestrator.costs import CostSummaryService
from gtaf_factory.schemas.repo_profile import PROFILE_SCHEMA_VERSION
from tests.fakes.llm_provider import FakeLLMProvider
from tests.repo_profile.support import Env, analysis_json, make_workflow

PROFILE_EVENTS = (
    AuditEventType.REPO_PROFILE_GENERATED,
    AuditEventType.REPO_PROFILE_REUSED,
    AuditEventType.REPO_PROFILE_SKIPPED,
    AuditEventType.REPO_PROFILE_FAILED,
)


def events(db: Session, workflow_id: Any) -> list[AuditEvent]:
    return list(
        db.scalars(
            select(AuditEvent)
            .where(AuditEvent.workflow_id == workflow_id, AuditEvent.event_type.in_(PROFILE_EVENTS))
            .order_by(AuditEvent.sequence)
        )
    )


def executions(db: Session, workflow_id: Any) -> list[AgentExecution]:
    return list(
        db.scalars(
            select(AgentExecution).where(
                AgentExecution.workflow_id == workflow_id,
                AgentExecution.agent_type == "repo_profile",
            )
        )
    )


def profile_rows(db: Session) -> list[RepoProfile]:
    """The profiles this test created: ``now()`` is the start of the test's own transaction, so
    rows a developer's live runs committed to the same database are left out."""
    return list(db.scalars(select(RepoProfile).where(RepoProfile.created_at >= func.now())))


def leftovers(env: Env) -> list[Path]:
    root = env.workspaces.root
    return list(root.glob("*/*")) if root.exists() else []


class Recorder:
    """Wraps the GitLab service and records every method the profile step calls on it."""

    def __init__(self, inner: Any, *, stale_sha: str | None = None) -> None:
        self._inner = inner
        self._stale_sha = stale_sha
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        target = getattr(self._inner, name)
        if not callable(target):
            return target

        def call(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            if name == "get_remote_ref_sha" and self._stale_sha:
                return self._stale_sha
            return target(*args, **kwargs)

        return call


# ----- generation and the cache --------------------------------------------------------------


def test_first_run_generates_stores_and_audits(db: Session, env: Env) -> None:
    workflow = make_workflow(db)
    fake = FakeLLMProvider(responses=[analysis_json()], estimated_cost_usd=0.001)

    ref = env.service(db, fake).ensure_profile(workflow.workflow_id)

    assert ref is not None and not ref.reused
    assert ref.commit_sha == env.head() and ref.branch == "main"
    assert len(fake.calls) == 1
    [row] = profile_rows(db)
    assert row.profile_id == ref.profile_id
    assert (row.project_path, row.commit_sha, row.schema_version) == (
        ref.project_path,
        env.head(),
        PROFILE_SCHEMA_VERSION,
    )
    assert row.created_by_workflow_id == workflow.workflow_id
    assert row.content["generated"] is True and "files win" in row.content["disclaimer"]
    assert [f["name"] for f in row.content["analysis"]["features"]] == [
        "Session scheduling",
        "Streak tracking",
    ]
    # the deterministic facts are in the stored profile too
    assert ("test", "npm test") in {
        (c["kind"], c["command"]) for c in row.content["facts"]["commands"]
    }

    [event] = events(db, workflow.workflow_id)
    assert event.event_type == AuditEventType.REPO_PROFILE_GENERATED
    meta = event.event_metadata or {}
    assert meta["commit_sha"] == env.head() and meta["branch"] == "main"
    assert meta["prompt_version"] == "repo-profile-v5"
    assert meta["schema_version"] == PROFILE_SCHEMA_VERSION
    assert meta["profile_id"] == str(row.profile_id) and meta["features"] == 2

    [execution] = executions(db, workflow.workflow_id)
    assert execution.status == AgentExecutionStatus.SUCCEEDED
    assert (execution.input_tokens, execution.output_tokens) == (42, 17)
    assert execution.estimated_cost is not None and float(execution.estimated_cost) == 0.001
    assert leftovers(env) == []


def test_same_commit_is_reused_with_no_model_call_and_no_new_cost(db: Session, env: Env) -> None:
    first_wf, second_wf = make_workflow(db), make_workflow(db)
    fake = FakeLLMProvider(responses=[analysis_json()])
    service = env.service(db, fake)

    first = service.ensure_profile(first_wf.workflow_id)
    second = service.ensure_profile(second_wf.workflow_id)

    assert first is not None and second is not None
    assert second.reused and second.profile_id == first.profile_id
    assert len(fake.calls) == 1  # the model was not asked again
    assert len(profile_rows(db)) == 1
    assert executions(db, second_wf.workflow_id) == []  # nothing spent
    [event] = events(db, second_wf.workflow_id)
    assert event.event_type == AuditEventType.REPO_PROFILE_REUSED
    assert (event.event_metadata or {})["commit_sha"] == env.head()


def test_a_new_commit_on_the_branch_builds_a_new_profile(db: Session, env: Env) -> None:
    first_wf, second_wf = make_workflow(db), make_workflow(db)
    fake = FakeLLMProvider(responses=[analysis_json(), analysis_json()])
    service = env.service(db, fake)
    first = service.ensure_profile(first_wf.workflow_id)
    old_sha = env.head()

    new_sha = env.push_commit("extra.py", "x = 1\n")
    second = service.ensure_profile(second_wf.workflow_id)

    assert first is not None and second is not None
    assert new_sha != old_sha
    assert second.commit_sha == new_sha and not second.reused
    assert second.profile_id != first.profile_id
    assert len(fake.calls) == 2
    assert {r.commit_sha for r in profile_rows(db)} == {old_sha, new_sha}
    # the new profile was built from the new commit's files
    assert "extra.py" in second.content.facts.layout


def test_the_profile_is_keyed_to_the_commit_actually_analysed(db: Session, env: Env) -> None:
    """The branch moves between the SHA lookup and the clone: never store new content under the
    old SHA."""
    workflow = make_workflow(db)
    old_sha = env.head()
    gitlab = Recorder(env.gitlab, stale_sha=old_sha)
    new_sha = env.push_commit("moved.py", "y = 2\n")

    ref = env.service(
        db, FakeLLMProvider(responses=[analysis_json()]), gitlab=gitlab
    ).ensure_profile(workflow.workflow_id)

    assert ref is not None
    assert ref.commit_sha == new_sha != old_sha
    assert "moved.py" in ref.content.facts.layout
    assert [r.commit_sha for r in profile_rows(db)] == [new_sha]


def test_a_concurrent_writer_of_the_same_commit_is_not_an_error(
    db: Session, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_wf, second_wf = make_workflow(db), make_workflow(db)
    fake = FakeLLMProvider(responses=[analysis_json(), analysis_json()])
    service = env.service(db, fake)
    first = service.ensure_profile(first_wf.workflow_id)
    assert first is not None

    real_find = service._find
    seen = {"n": 0}

    def find_misses_once(*args: Any) -> Any:
        seen["n"] += 1
        return None if seen["n"] == 1 else real_find(*args)

    monkeypatch.setattr(service, "_find", find_misses_once)
    second = service.ensure_profile(second_wf.workflow_id)

    assert second is not None and second.profile_id == first.profile_id
    assert len(profile_rows(db)) == 1


# ----- read-only ---------------------------------------------------------------------------------


def test_only_read_operations_are_used_and_nothing_is_left_behind(db: Session, env: Env) -> None:
    workflow = make_workflow(db)
    recorder = Recorder(env.gitlab)
    heads_before = env.head()

    env.service(db, FakeLLMProvider(responses=[analysis_json()]), gitlab=recorder).ensure_profile(
        workflow.workflow_id
    )

    assert set(recorder.calls) <= {"verify_repository", "get_remote_ref_sha", "clone_repository"}
    assert "clone_repository" in recorder.calls
    assert env.head() == heads_before  # the existing branch did not move
    branches = subprocess.run(
        ["git", "for-each-ref", "--format=%(refname:short)", "refs/heads"],
        cwd=env.bare,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert branches == ["main"]  # no working branch was created either
    assert leftovers(env) == []


def test_a_reuse_does_not_clone_at_all(db: Session, env: Env) -> None:
    first_wf, second_wf = make_workflow(db), make_workflow(db)
    env.service(db, FakeLLMProvider(responses=[analysis_json()])).ensure_profile(
        first_wf.workflow_id
    )
    recorder = Recorder(env.gitlab)

    env.service(db, FakeLLMProvider(), gitlab=recorder).ensure_profile(second_wf.workflow_id)

    assert "clone_repository" not in recorder.calls
    assert "get_remote_ref_sha" in recorder.calls


# ----- advisory failures --------------------------------------------------------------------------


def test_an_answer_that_never_validates_returns_none_and_records_the_failure(
    db: Session, env: Env
) -> None:
    workflow = make_workflow(db)
    fake = FakeLLMProvider(responses=["not json", "{}", '{"summary": "x", "bogus": 1}'])

    ref = env.service(db, fake).ensure_profile(workflow.workflow_id)

    assert ref is None
    assert len(fake.calls) == 3  # one try + two bounded retries
    assert profile_rows(db) == []  # nothing half-written
    [event] = events(db, workflow.workflow_id)
    assert event.event_type == AuditEventType.REPO_PROFILE_FAILED
    assert (event.event_metadata or {})["category"] == "SCHEMA_VALIDATION"
    [execution] = executions(db, workflow.workflow_id)
    assert execution.status == AgentExecutionStatus.FAILED
    assert execution.retry_count == 2
    assert execution.input_tokens == 3 * 42  # what the failed attempts spent is kept
    assert leftovers(env) == []


def test_a_corrected_answer_succeeds_and_the_model_is_told_what_was_wrong(
    db: Session, env: Env
) -> None:
    workflow = make_workflow(db)
    fake = FakeLLMProvider(responses=['{"summary": "x", "bogus": 1}', analysis_json()])

    ref = env.service(db, fake).ensure_profile(workflow.workflow_id)

    assert ref is not None
    assert len(fake.calls) == 2
    retry_messages = fake.calls[1]
    assert retry_messages[-2].content == '{"summary": "x", "bogus": 1}'  # its own rejected answer
    assert (
        "failed validation" in retry_messages[-1].content and "bogus" in retry_messages[-1].content
    )
    [execution] = executions(db, workflow.workflow_id)
    assert execution.status == AgentExecutionStatus.SUCCEEDED and execution.retry_count == 1


def test_a_model_provider_failure_is_recorded_and_the_run_carries_on(db: Session, env: Env) -> None:
    workflow = make_workflow(db)

    ref = env.service(db, FakeLLMProvider(responses=[])).ensure_profile(workflow.workflow_id)

    assert ref is None
    [event] = events(db, workflow.workflow_id)
    assert event.event_type == AuditEventType.REPO_PROFILE_FAILED
    assert (event.event_metadata or {})["category"] == "LLM_API_ERROR"
    [execution] = executions(db, workflow.workflow_id)
    assert execution.status == AgentExecutionStatus.FAILED
    assert profile_rows(db) == [] and leftovers(env) == []


def test_a_gitlab_failure_is_recorded_without_asking_the_model(db: Session, env: Env) -> None:
    workflow = make_workflow(db)

    class Broken:
        def verify_repository(self, *_a: Any, **_k: Any) -> Any:
            raise RepositoryNotFoundError("project not found")

    fake = FakeLLMProvider(responses=[analysis_json()])
    ref = env.service(db, fake, gitlab=Broken()).ensure_profile(workflow.workflow_id)

    assert ref is None
    assert fake.calls == []
    [event] = events(db, workflow.workflow_id)
    assert event.event_type == AuditEventType.REPO_PROFILE_FAILED
    assert (event.event_metadata or {})["category"] == "GITLAB_ERROR"
    assert executions(db, workflow.workflow_id) == []


def test_a_repository_with_nothing_to_profile_is_skipped(db: Session, tmp_path: Path) -> None:
    empty = Env(tmp_path, only_secrets=True)
    workflow = make_workflow(db)
    fake = FakeLLMProvider(responses=[analysis_json()])

    ref = empty.service(db, fake).ensure_profile(workflow.workflow_id)

    assert ref is None and fake.calls == []
    [event] = events(db, workflow.workflow_id)
    assert event.event_type == AuditEventType.REPO_PROFILE_SKIPPED
    assert "no files" in (event.event_metadata or {})["reason"]
    assert leftovers(empty) == []


# ----- cost reporting ---------------------------------------------------------------


def test_the_cost_summary_lists_the_profile_run_first(db: Session, env: Env) -> None:
    workflow = make_workflow(db)
    env.service(db, FakeLLMProvider(responses=[analysis_json()])).ensure_profile(
        workflow.workflow_id
    )

    cost = CostSummaryService(db).for_workflow(workflow.workflow_id)

    [agent] = cost.agents
    assert (agent.agent, agent.display_name) == ("repo_profile", "Repo Profile")
    assert agent.runs[0].label == "profile generation"
