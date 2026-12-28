"""Onboarding as a gate: a pinned profile for every workflow, or a stopped workflow.

Real database (rolled back), real git on a local bare remote, scripted language model.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.audit_event import AuditEvent, AuditEventType
from gtaf_factory.database.models.validation_config_draft import (
    ValidationConfigDraft,
    ValidationConfigStatus,
)
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.repo_profile.service import RepoOnboardingFailedError
from tests.fakes.llm_provider import FakeLLMProvider
from tests.repo_profile.support import Env, analysis_json, make_workflow


def event_types(db: Session, workflow_id: Any) -> list[AuditEventType]:
    return list(
        db.scalars(
            select(AuditEvent.event_type)
            .where(AuditEvent.workflow_id == workflow_id)
            .order_by(AuditEvent.sequence)
        )
    )


def test_onboarding_pins_the_profile_and_drafts_a_check_list(env: Env, db: Session) -> None:
    workflow = make_workflow(db)
    service = env.service(db, FakeLLMProvider(responses=[analysis_json()]))

    ref = service.onboard(workflow.workflow_id)

    assert workflow.repo_profile_id == ref.profile_id
    assert service.pinned(workflow.workflow_id) is not None
    types = event_types(db, workflow.workflow_id)
    assert AuditEventType.REPO_PROFILE_GENERATED in types
    assert AuditEventType.REPO_PROFILE_PINNED in types
    draft = db.scalars(select(ValidationConfigDraft)).one()
    assert draft.status is ValidationConfigStatus.DRAFT
    assert "pytest" in draft.content  # from [tool.pytest] in the fixture's pyproject.toml
    assert AuditEventType.VALIDATION_CONFIG_DRAFTED in types


def test_without_a_profile_the_workflow_fails_before_any_agent(env: Env, db: Session) -> None:
    workflow = make_workflow(db)
    service = env.service(db, FakeLLMProvider(responses=["not json"] * 3), retries=2)

    with pytest.raises(RepoOnboardingFailedError) as raised:
        service.onboard(workflow.workflow_id)

    assert raised.value.category == "SCHEMA_VALIDATION"
    assert workflow.current_state is WorkflowState.FAILED
    assert workflow.repo_profile_id is None
    types = event_types(db, workflow.workflow_id)
    assert AuditEventType.REPO_PROFILE_FAILED in types


def test_a_revision_that_cannot_reprofile_keeps_the_pinned_profile(env: Env, db: Session) -> None:
    workflow = make_workflow(db)
    first = env.service(db, FakeLLMProvider(responses=[analysis_json()])).onboard(
        workflow.workflow_id
    )
    env.push_commit("NEW_FILE.md", "changes the tree, so a new analysis is needed\n")

    again = env.service(db, FakeLLMProvider(responses=["no"] * 3), retries=2).onboard(
        workflow.workflow_id
    )

    assert again.profile_id == first.profile_id
    assert workflow.current_state is WorkflowState.NEW


def test_a_commit_that_changes_nothing_the_model_reads_reuses_the_analysis(
    env: Env, db: Session
) -> None:
    workflow = make_workflow(db)
    fake = FakeLLMProvider(responses=[analysis_json()])
    first = env.service(db, fake).onboard(workflow.workflow_id)
    # Same outline (def streak()), same tree, same docs: only a function body changes.
    env.push_commit("src/streaks.py", "def streak():\n    return 1\n")

    second_wf = make_workflow(db)
    again = env.service(db, FakeLLMProvider(responses=[])).onboard(second_wf.workflow_id)

    assert again.commit_sha != first.commit_sha
    assert again.content.analysis == first.content.analysis
    assert len(fake.calls) == 1  # the second commit cost no model call


def test_a_repository_the_sandbox_cannot_build_is_stopped(env: Env, db: Session) -> None:
    workflow = make_workflow(db)
    service = env.service(db, FakeLLMProvider(responses=[analysis_json()]))
    original = service.ensure_profile

    def go_only(workflow_id: Any) -> Any:
        ref = original(workflow_id)
        facts = ref.content.facts.model_copy(
            update={"languages": ["Go"], "unsupported_languages": ["Go"]}
        )
        content = ref.content.model_copy(update={"facts": facts})
        return type(ref)(**{**{f: getattr(ref, f) for f in ref.__slots__}, "content": content})

    service.ensure_profile = go_only  # type: ignore[method-assign]

    with pytest.raises(RepoOnboardingFailedError) as raised:
        service.onboard(workflow.workflow_id)
    assert raised.value.category == "UNSUPPORTED_STACK"
    assert workflow.current_state is WorkflowState.FAILED


def _go_only(service: Any) -> None:
    """Make the profile say the repository is Go, whatever the fixture holds."""
    original = service.ensure_profile

    def patched(workflow_id: Any) -> Any:
        ref = original(workflow_id)
        facts = ref.content.facts.model_copy(
            update={"languages": ["Go"], "unsupported_languages": ["Go"]}
        )
        content = ref.content.model_copy(update={"facts": facts})
        return type(ref)(**{**{f: getattr(ref, f) for f in ref.__slots__}, "content": content})

    service.ensure_profile = patched


def test_a_session_that_can_ask_a_person_gets_a_question_instead_of_a_failure(
    env: Env, db: Session
) -> None:
    from gtaf_factory.orchestrator.repo_profile.service import StackOnboardingRequired

    workflow = make_workflow(db)
    service = env.service(db, FakeLLMProvider(responses=[analysis_json()]), stack_onboarding=True)
    _go_only(service)

    with pytest.raises(StackOnboardingRequired) as raised:
        service.onboard(workflow.workflow_id)

    assert isinstance(raised.value, RepoOnboardingFailedError)  # old handlers still work
    assert raised.value.category == "UNSUPPORTED_STACK" and raised.value.languages == ["Go"]
    assert workflow.current_state is WorkflowState.NEW  # nothing failed: it waits


def test_a_stack_added_since_the_profile_was_made_counts(
    env: Env, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gtaf_factory.orchestrator.repo_profile.service as module

    class Registry:
        def languages(self) -> frozenset[str]:
            return frozenset({"Python", "JavaScript", "Go"})

    workflow = make_workflow(db)
    service = env.service(db, FakeLLMProvider(responses=[analysis_json()]), stack_onboarding=True)
    _go_only(service)  # the stored profile still says Go is unsupported
    monkeypatch.setattr(module, "get_registry", lambda: Registry())

    ref = service.onboard(workflow.workflow_id)

    assert ref.content.facts.languages == ["Go"]  # no question, no failure
    assert workflow.current_state is not WorkflowState.FAILED


class _GoRegistry:
    """A registry that lists Go (its files were written) with one toolchain that carries it."""

    class _Toolchain:
        languages = ("Go",)

    toolchains = {"go": _Toolchain()}

    def languages(self) -> frozenset[str]:
        return frozenset({"Python", "JavaScript", "Go"})


def _stack_row(db: Session, project: str, status: str, *, applied: bool = True) -> None:
    from datetime import UTC, datetime

    from gtaf_factory.database.models.stack_proposal import StackProposal, StackProposalStatus

    db.add(
        StackProposal(
            project_path=project,
            status=StackProposalStatus(status),
            bundle_id="go",
            image="ai-factory-go:0.1.0",
            needed=["go"],
            added=["go"],
            manifest={},
            files={},
            files_hash="0" * 64,
            diff="",
            summary={},
            applied_at=datetime.now(UTC) if applied else None,
        )
    )
    db.flush()


def test_a_written_stack_that_failed_verification_still_stops_the_workflow(
    env: Env, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Writing a stack's files makes the registry list its language at once. Resuming a workflow
    whose stack failed its check in the sandbox used to go straight on to the PM Agent."""
    import gtaf_factory.orchestrator.repo_profile.service as module
    from gtaf_factory.orchestrator.repo_profile.service import StackOnboardingRequired

    workflow = make_workflow(db)
    service = env.service(db, FakeLLMProvider(responses=[analysis_json()]), stack_onboarding=True)
    project = service.ensure_profile(workflow.workflow_id).project_path
    _go_only(service)
    monkeypatch.setattr(module, "get_registry", lambda: _GoRegistry())
    _stack_row(db, project, "FAILED")

    with pytest.raises(StackOnboardingRequired) as raised:
        service.onboard(workflow.workflow_id)

    assert raised.value.languages == ["Go"]
    assert workflow.current_state is not WorkflowState.FAILED  # it waits for the stack


def test_an_applied_stack_that_was_never_verified_also_waits(
    env: Env, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gtaf_factory.orchestrator.repo_profile.service as module
    from gtaf_factory.orchestrator.repo_profile.service import StackOnboardingRequired

    workflow = make_workflow(db)
    service = env.service(db, FakeLLMProvider(responses=[analysis_json()]), stack_onboarding=True)
    project = service.ensure_profile(workflow.workflow_id).project_path
    _go_only(service)
    monkeypatch.setattr(module, "get_registry", lambda: _GoRegistry())
    _stack_row(db, project, "APPLIED")

    with pytest.raises(StackOnboardingRequired):
        service.onboard(workflow.workflow_id)


def test_a_verified_stack_counts(env: Env, db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    import gtaf_factory.orchestrator.repo_profile.service as module

    workflow = make_workflow(db)
    service = env.service(db, FakeLLMProvider(responses=[analysis_json()]), stack_onboarding=True)
    project = service.ensure_profile(workflow.workflow_id).project_path
    _go_only(service)
    monkeypatch.setattr(module, "get_registry", lambda: _GoRegistry())
    _stack_row(db, project, "VERIFIED")

    ref = service.onboard(workflow.workflow_id)

    assert ref.content.facts.languages == ["Go"]
    assert workflow.current_state is not WorkflowState.FAILED
