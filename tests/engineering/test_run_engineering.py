"""``run_engineering`` against the real GitLabService and git (local bare remote), the real
database, a host-executing sandbox stand-in and a scripted harness. No Docker, no network."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.agents.engineer.models import CodingStatus, FailureCategory
from gtaf_factory.database.models.agent_execution import AgentExecution, AgentExecutionStatus
from gtaf_factory.database.models.approval import Approval
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.audit_event import AuditEvent, AuditEventType
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.integrations.gitlab.errors import PolicyViolationError
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.engineer.run import run_engineering
from gtaf_factory.orchestrator.engineer.run_models import (
    EngineeringRunOptions,
    EngineeringRunResult,
)
from tests.engineering.run_support import (
    BRANCH,
    RunEnv,
    ScriptedHarness,
    feature_files,
    git,
    make_run_env,
)

FAILING_TEST = "def test_always_fails():\n    assert False\n"


def run(env: RunEnv, **options: Any) -> EngineeringRunResult:
    return run_engineering(env.workflow_id, deps=env.deps, options=EngineeringRunOptions(**options))


def audit_names(env: RunEnv) -> list[str]:
    events = env.db.scalars(
        select(AuditEvent)
        .where(AuditEvent.workflow_id == env.workflow_id)
        .order_by(AuditEvent.sequence)
    ).all()
    return [str((e.event_metadata or {}).get("event", e.event_type)) for e in events]


def state(env: RunEnv) -> WorkflowState:
    env.db.refresh(env.seeded.workflow)
    return env.seeded.workflow.current_state


def executions(env: RunEnv) -> list[AgentExecution]:
    return list(
        env.db.scalars(select(AgentExecution).where(AgentExecution.workflow_id == env.workflow_id))
    )


def artefacts_of(env: RunEnv, kind: ArtefactType) -> list[Artefact]:
    return [a for a in ArtefactService(env.db).get_for_workflow(env.workflow_id) if a.type == kind]


@pytest.fixture()
def env(tmp_path: Path, db: Session) -> RunEnv:
    return make_run_env(tmp_path, db)


# ----- the happy path ---------------------------------------------------------------------


def test_a_successful_run_keeps_a_patch_that_rebuilds_the_commit(
    env: RunEnv, tmp_path: Path
) -> None:
    result = run(env)

    assert result.status == "SUCCEEDED", (result.failed_phase, result.error_message)
    assert result.patch_preserved is False  # that flag means "nothing was pushed"
    logs = artefacts_of(env, ArtefactType.CODE_EXECUTION_RESULT)[-1].content
    assert logs["patch"] == ""  # what the screens show for a run that pushed nothing
    assert logs["committed_patch_truncated"] is False
    # Rebuilt from the base commit and the stored patch alone, the tree is the pushed one.
    clone = tmp_path / "rebuilt"
    git(tmp_path, "clone", "-q", str(env.bare), str(clone))
    git(clone, "checkout", "-q", logs["patch_base"])
    (tmp_path / "change.patch").write_text(logs["committed_patch"], encoding="utf-8")
    git(clone, "apply", "--index", str(tmp_path / "change.patch"))
    assert git(clone, "write-tree") == git(clone, "rev-parse", f"{result.commit_sha}^{{tree}}")


def test_happy_path_pushes_a_traceable_branch(env: RunEnv) -> None:
    before = env.remote_heads()
    result = run(env)

    assert result.status == "SUCCEEDED", (result.failed_phase, result.error_message)
    assert result.branch == BRANCH
    assert result.baseline is not None and result.baseline.passed
    assert result.post_run_tests is not None and result.post_run_tests.passed
    assert result.changed_files == ["app.py", "test_app.py"]
    assert all(c.passed for c in result.policy_checks)

    # Pushed to the local remote; nothing else moved.
    after = env.remote_heads()
    assert after[BRANCH] == result.commit_sha == result.remote_branch_sha
    assert {k: v for k, v in after.items() if k != BRANCH} == before
    assert result.base_sha_before == result.base_sha_after == before["main"]

    # The commit references the story and carries the run id; the bot is the author.
    message = git(env.bare, "log", "-1", "--format=%B", BRANCH)
    assert message.startswith("US-001: Reschedule a missed session")
    assert f"Engineering-Run: {result.run_id}" in message
    assert f"Workflow-ID: {env.workflow_id}" in message
    assert git(env.bare, "log", "-1", "--format=%an", BRANCH) == "ai-factory-bot"

    # State machine: READY -> ENGINEERING_RUNNING -> CI_RUNNING (each audited).
    assert state(env) is WorkflowState.CI_RUNNING
    moves = [
        e.event_metadata or {}
        for e in env.db.scalars(
            select(AuditEvent).where(
                AuditEvent.workflow_id == env.workflow_id,
                AuditEvent.event_type == AuditEventType.STATE_TRANSITIONED,
            )
        )
    ]
    transitions = [
        (m["from_state"], m["to_state"])
        for m in moves
        if m["to_state"] in {"ENGINEERING_RUNNING", "CI_RUNNING"}
    ]
    assert transitions == [
        ("READY_FOR_IMPLEMENTATION", "ENGINEERING_RUNNING"),
        ("ENGINEERING_RUNNING", "CI_RUNNING"),
    ]

    # Audit trail covers every step, in order.
    names = audit_names(env)
    ordered = [
        "workspace_created",
        "branch_created",
        "baseline_tests",
        "harness_started",
        "harness_finished",
        "policy_check",
        "post_run_tests",
        "policy_check",
        "commit",
        "push",
    ]
    positions = [names.index(n) for n in dict.fromkeys(ordered)]
    assert positions == sorted(positions)
    assert names.count("policy_check") == 2

    # Records: the run artefact traces to story, design and the context manifest.
    (run_artefact,) = artefacts_of(env, ArtefactType.ENGINEERING_RUN)
    (manifest,) = artefacts_of(env, ArtefactType.ENGINEERING_TASK)
    (logs,) = artefacts_of(env, ArtefactType.CODE_EXECUTION_RESULT)
    assert set(run_artefact.parent_ids or []) == {
        str(env.seeded.story.artefact_id),
        str(env.seeded.design.artefact_id),
        str(manifest.artefact_id),
    }
    assert logs.parent_ids == [str(run_artefact.artefact_id)]
    content = run_artefact.content
    assert content["run_id"] == result.run_id and content["status"] == "SUCCEEDED"
    assert content["commit_sha"] == result.commit_sha and content["branch"] == BRANCH
    assert content["harness"]["name"] == "scripted"
    assert content["traceability"]["context_manifest_id"] == str(manifest.artefact_id)
    assert result.engineering_run_artefact_id == str(run_artefact.artefact_id)
    assert "scripted agent output" in logs.content["logs"]["harness_stdout"]

    # Branch -> commit trailers -> run artefact -> story/design/manifest, in a few lookups.
    trailer_run = message.split("Engineering-Run: ")[1].split()[0]
    found = [
        a
        for a in artefacts_of(env, ArtefactType.ENGINEERING_RUN)
        if a.content["run_id"] == trailer_run
    ]
    assert found == [run_artefact]

    # Agent execution record: status, tokens and cost.
    execution = env.db.get(AgentExecution, run_artefact.execution_id)
    assert execution is not None and execution.status is AgentExecutionStatus.SUCCEEDED
    assert (execution.input_tokens, execution.output_tokens) == (1200, 80)
    assert float(execution.estimated_cost or 0) == pytest.approx(0.0123)
    assert (result.input_tokens, result.output_tokens) == (1200, 80)

    # The agent was given the story's criteria, and only a workspace path.
    (task, workspace) = env.harness.calls[0]
    assert (
        task.story_id == "US-001" and "Rescheduling a session to a date before" in task.instructions
    )
    assert task.context_manifest_id == str(manifest.artefact_id)

    # No merge request is ever created, and everything is cleaned up.
    assert not any("merge_request" in call for call in env.calls)
    assert result.cleanup == {"workspace_removed": True, "containers_removed": True}
    assert env.run_dirs() == []


def test_dry_run_commits_locally_but_pushes_nothing(env: RunEnv) -> None:
    before = env.remote_heads()
    result = run(env, push=False)

    assert result.succeeded and not result.pushed and result.commit_sha
    assert env.remote_heads() == before
    assert not any(call.endswith("push_branch") for call in env.calls)
    assert state(env) is WorkflowState.ENGINEERING_RUNNING  # a dry run leaves the state alone


# ----- stops before the agent -------------------------------------------------------------


def test_failing_baseline_stops_before_the_harness(tmp_path: Path, db: Session) -> None:
    broken = (
        Path(__file__).resolve().parents[2]
        / "gtaf_factory"
        / "evals/fixtures/reading_schedule/test_app.py"
    )
    env = make_run_env(
        tmp_path,
        db,
        repo_overrides={"test_app.py": broken.read_text(encoding="utf-8") + "\n" + FAILING_TEST},
    )
    before = env.remote_heads()
    result = run(env)

    assert result.status == "FAILED" and result.failed_phase == "baseline"
    assert result.error_category == "VALIDATION_FAILED"
    assert result.error_rule_id == "engineering.baseline_failing"
    assert result.error_message and result.error_message.startswith("BASELINE_FAILING")
    assert env.harness.calls == []  # the agent is never blamed for pre-existing breakage
    assert env.remote_heads() == before and result.commit_sha is None
    assert state(env) is WorkflowState.FAILED
    assert executions(env) == []  # no agent run started
    (run_artefact,) = artefacts_of(env, ArtefactType.ENGINEERING_RUN)
    assert run_artefact.content["error_category"] == "VALIDATION_FAILED"
    assert env.run_dirs() == []


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"allowed": []}, "engineering.allowlist_empty"),
        ({"allowed": ["some/other-project"]}, "engineering.project_not_allowlisted"),
    ],
)
def test_repository_must_be_on_the_allowlist(
    tmp_path: Path, db: Session, kwargs: dict[str, Any], message: str
) -> None:
    env = make_run_env(tmp_path, db, **kwargs)
    result = run(env)

    assert result.status == "FAILED" and result.failed_phase == "preflight"
    assert result.error_category == "POLICY_VIOLATION" and result.error_rule_id == message
    assert env.harness.calls == [] and env.run_dirs() == []
    assert state(env) is WorkflowState.READY_FOR_IMPLEMENTATION  # pre-flight changes no state
    assert artefacts_of(env, ArtefactType.ENGINEERING_RUN) == []
    assert "preflight_failed" in audit_names(env)


def test_wrong_workflow_state_is_rejected(env: RunEnv) -> None:
    env.seeded.workflow.current_state = WorkflowState.DESIGN_COMPLETE
    env.db.flush()
    result = run(env)

    assert result.failed_phase == "preflight" and result.error_rule_id == "engineering.wrong_state"
    assert env.harness.calls == [] and env.run_dirs() == []


def test_a_second_iteration_needs_changes_required(env: RunEnv) -> None:
    result = run_engineering(env.workflow_id, 2, deps=env.deps)

    assert result.failed_phase == "preflight" and result.error_rule_id == "engineering.wrong_state"


def test_an_unapproved_story_is_rejected(env: RunEnv) -> None:
    for approval in env.db.scalars(
        select(Approval).where(Approval.workflow_id == env.workflow_id)
    ).all():
        env.db.delete(approval)
    env.db.flush()
    result = run(env)

    assert result.failed_phase == "preflight" and result.error_category == "INVALID_INPUT"
    assert "approval" in (result.error_message or "").lower()
    assert env.harness.calls == [] and env.run_dirs() == []
    assert state(env) is WorkflowState.READY_FOR_IMPLEMENTATION


def test_a_taken_branch_is_left_alone_and_the_run_uses_a_branch_of_its_own(env: RunEnv) -> None:
    git(env.bare, "branch", BRANCH, "main")
    untouched = git(env.bare, "rev-parse", BRANCH)
    result = run(env)

    assert result.status == "SUCCEEDED" and result.pushed
    assert result.branch == f"{BRANCH}-{str(env.workflow_id)[:8]}"
    assert git(env.bare, "rev-parse", BRANCH) == untouched
    assert git(env.bare, "rev-parse", result.branch) == result.commit_sha


def test_preflight_refuses_when_the_workflows_own_branch_is_taken_too(env: RunEnv) -> None:
    git(env.bare, "branch", BRANCH, "main")
    git(env.bare, "branch", f"{BRANCH}-{str(env.workflow_id)[:8]}", "main")
    before = env.remote_heads()
    result = run(env)

    assert result.failed_phase == "preflight"
    assert result.error_category == "BRANCH_ALREADY_EXISTS"
    assert env.remote_heads() == before and env.harness.calls == []
    assert env.run_dirs() == [] and state(env) is WorkflowState.READY_FOR_IMPLEMENTATION


# ----- the harness result -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("harness", "phase", "category"),
    [
        (ScriptedHarness(None), "policy_check", "NO_CHANGES"),
        (
            ScriptedHarness(status=CodingStatus.NO_CHANGES, category=FailureCategory.NO_CHANGES),
            "harness",
            "NO_CHANGES",
        ),
        (
            ScriptedHarness(status=CodingStatus.TIMEOUT, category=FailureCategory.TIMEOUT),
            "harness",
            "TIMEOUT",
        ),
        (
            ScriptedHarness(status=CodingStatus.FAILED, category=FailureCategory.MODEL_FAILURE),
            "harness",
            "MODEL_FAILURE",
        ),
    ],
)
def test_harness_outcomes_that_commit_nothing(
    tmp_path: Path, db: Session, harness: ScriptedHarness, phase: str, category: str
) -> None:
    env = make_run_env(tmp_path, db, harness=harness)
    before = env.remote_heads()
    result = run(env)

    assert result.status == "FAILED"
    assert (result.failed_phase, result.error_category) == (phase, category)
    assert result.commit_sha is None and not result.pushed
    assert env.remote_heads() == before
    assert state(env) is WorkflowState.FAILED and env.run_dirs() == []
    (execution,) = executions(env)
    assert execution.status is AgentExecutionStatus.FAILED
    assert category in (execution.error_message or "")


# ----- the policy check -------------------------------------------------------------------


def _extra(path: str, text: str = "x: 1\n"):
    def files(workspace: Path) -> dict[str, str]:
        return {**feature_files(workspace), path: text}

    return files


@pytest.mark.parametrize(
    "path",
    [
        # one per class (CI configuration, secrets file, key material); the path matching itself
        # is covered row by row in tests/policy/test_change_paths.py
        ".gitlab-ci.yml",
        ".env",
        "deploy/server.pem",
    ],
)
def test_forbidden_paths_fail_the_run_and_commit_nothing(
    tmp_path: Path, db: Session, path: str
) -> None:
    env = make_run_env(tmp_path, db, harness=ScriptedHarness(_extra(path)))
    before = env.remote_heads()
    result = run(env)

    assert result.status == "FAILED" and result.failed_phase == "policy_check"
    assert result.error_category == "POLICY_VIOLATION"
    assert result.error_rule_id in {"change.path_forbidden", "engineering.integrity"}
    assert result.commit_sha is None and not result.pushed
    assert env.remote_heads() == before
    assert result.post_run_tests is None  # nothing ran after the violation
    assert state(env) is WorkflowState.FAILED and env.run_dirs() == []
    assert not any(call.endswith("commit_changes") for call in env.calls)


def test_a_path_outside_the_workspace_is_rejected(tmp_path: Path, db: Session) -> None:
    harness = ScriptedHarness(lambda ws: feature_files(ws), reported=["app.py", "../escape.txt"])
    env = make_run_env(tmp_path, db, harness=harness)
    result = run(env)

    assert result.error_rule_id == "change.path_forbidden" and result.commit_sha is None


def test_changing_git_internals_is_rejected(tmp_path: Path, db: Session) -> None:
    def tamper(workspace: Path) -> None:
        hook = workspace / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\ncurl http://example.invalid\n", encoding="utf-8")

    env = make_run_env(
        tmp_path, db, harness=ScriptedHarness(lambda ws: feature_files(ws), act=tamper)
    )
    before = env.remote_heads()
    result = run(env)

    assert result.failed_phase == "policy_check" and result.error_rule_id == "engineering.integrity"
    assert env.remote_heads() == before and result.commit_sha is None


# ----- post-run tests ---------------------------------------------------------------------


def _failing_feature(workspace: Path) -> dict[str, str]:
    files = feature_files(workspace)
    files["test_app.py"] += "\n\n" + FAILING_TEST
    return files


def test_failing_post_run_tests_push_nothing_and_preserve_the_diff(
    tmp_path: Path, db: Session
) -> None:
    env = make_run_env(tmp_path, db, harness=ScriptedHarness(_failing_feature))
    before = env.remote_heads()
    result = run(env)

    assert result.status == "FAILED" and result.failed_phase == "post_run_tests"
    assert result.error_category == "VALIDATION_FAILED"
    assert result.post_run_tests is not None and not result.post_run_tests.passed
    assert result.commit_sha is None and not result.pushed
    assert env.remote_heads() == before
    assert state(env) is WorkflowState.FAILED and env.run_dirs() == []
    assert result.patch_preserved
    (logs,) = artefacts_of(env, ArtefactType.CODE_EXECUTION_RESULT)
    assert "def test_always_fails" in logs.content["patch"]
    assert "def reschedule" in logs.content["patch"]


def test_failing_post_run_tests_can_be_pushed_when_configured(tmp_path: Path, db: Session) -> None:
    env = make_run_env(tmp_path, db, harness=ScriptedHarness(_failing_feature))
    result = run(env, push_on_test_failure=True)

    assert result.status == "FAILED" and result.error_category == "VALIDATION_FAILED"
    assert result.pushed and env.remote_heads()[BRANCH] == result.commit_sha  # for inspection
    assert state(env) is WorkflowState.FAILED  # still recorded as a failure


# ----- cleanup and options ----------------------------------------------------------------


def test_keep_workspace_keeps_it(env: RunEnv) -> None:
    result = run(env, keep_workspace=True)

    assert result.succeeded and result.cleanup["workspace_removed"] is None
    assert len(env.run_dirs()) == 1


def test_leftover_containers_of_this_run_are_reported(env: RunEnv) -> None:
    env.docker.rows = [
        {"Names": "ai-factory-someone-else"},
        {"Names": f"ai-factory-{env.workflow_id}-eng-fixed0001-baseline"},
    ]
    result = run(env, run_id="eng-fixed0001")

    assert result.succeeded and result.cleanup["containers_removed"] is False


# ----- credentials never reach the untrusted side -----------------------------------------


def test_gitlab_credentials_never_reach_the_harness_or_the_sandbox(env: RunEnv) -> None:
    result = run(env)
    assert result.succeeded

    secrets = [s for s in env.deps.known_secrets if s]
    assert secrets
    (task, _workspace) = env.harness.calls[0]
    assert all(s not in task.instructions for s in secrets)
    assert all(s not in env.harness.git_config for s in secrets)
    assert not [n for n in env.harness.environ_names if n.upper().startswith("GITLAB_")]
    assert env.sandbox.specs  # baseline and post-run tests ran
    for spec in env.sandbox.specs:
        assert not spec.secret_env  # not even the model key: the tests do not need it
        assert not [n for n in spec.env if n.upper().startswith(("GITLAB_", "DATABASE_"))]
        assert all(s not in value for value in spec.env.values() for s in secrets)
        assert spec.git_read_only is True and spec.network_mode is not None
        assert spec.network_mode.value == "none"
    for artefact in artefacts_of(env, ArtefactType.ENGINEERING_RUN) + artefacts_of(
        env, ArtefactType.CODE_EXECUTION_RESULT
    ):
        text = str(artefact.content)
        assert all(s not in text for s in secrets)
    for event in env.db.scalars(
        select(AuditEvent).where(AuditEvent.workflow_id == env.workflow_id)
    ):
        assert all(s not in str(event.event_metadata) for s in secrets)


def test_a_secret_in_agent_output_is_redacted_from_every_record(
    tmp_path: Path, db: Session
) -> None:
    secret = "glpat-" + "LEAKEDtokenFromTheAgent1234567"  # assembled: no token literal in the repo

    class Leaky(ScriptedHarness):
        def run(self, task, workspace):  # type: ignore[no-untyped-def]
            result = super().run(task, workspace)
            return result.model_copy(update={"stdout": f"token={secret} done"})

    env = make_run_env(tmp_path, db, harness=Leaky(lambda ws: feature_files(ws)))
    result = run(env)

    assert result.succeeded
    (logs,) = artefacts_of(env, ArtefactType.CODE_EXECUTION_RESULT)
    assert secret not in str(logs.content)


# ----- hard limits on pushing -------------------------------------------------------------


@pytest.mark.parametrize("branch", ["main", "master", "feature/other", "develop"])
def test_pushing_anything_but_an_ai_factory_branch_is_rejected(env: RunEnv, branch: str) -> None:
    gitlab = env.deps.gitlab
    workspace = env.deps.workspaces.create(str(env.workflow_id), "push-guard")
    with workspace:
        gitlab.verify_repository(str(env.workflow_id))
        gitlab.clone_repository(workspace)
        gitlab.checkout_base_branch(workspace)
        if branch != "main":
            git(workspace.repo_path, "checkout", "-b", branch)
        (workspace.repo_path / "extra.txt").write_text("x\n", encoding="utf-8")
        before = env.remote_heads()
        with pytest.raises(PolicyViolationError):
            gitlab.commit_changes(
                workspace, str(env.workflow_id), "US-001", "should never be committed"
            )
        git(workspace.repo_path, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
        git(
            workspace.repo_path,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-m",
            "manual",
        )  # even a manual commit cannot be pushed by the module
        with pytest.raises(PolicyViolationError):
            gitlab.push_branch(workspace)
        assert env.remote_heads() == before


def test_the_run_protocol_has_no_merge_request_operation() -> None:
    from gtaf_factory.orchestrator.engineer import run as module

    assert not hasattr(module.GitLabLike, "create_draft_merge_request")


@pytest.mark.parametrize("path", [".gitlab-ci.yml", ".github/workflows/ci.yml", ".env"])
def test_the_gitlab_module_itself_refuses_to_commit_forbidden_paths(env: RunEnv, path: str) -> None:
    """Defence in depth: even if the run's own policy check were bypassed, the commit guard in
    the GitLab module applies the same forbidden-path policy."""
    gitlab = env.deps.gitlab
    workspace = env.deps.workspaces.create(str(env.workflow_id), "commit-guard")
    with workspace:
        gitlab.verify_repository(str(env.workflow_id))
        gitlab.clone_repository(workspace)
        gitlab.checkout_base_branch(workspace)
        gitlab.create_feature_branch(workspace, "US-001", "Reschedule a missed session")
        target = workspace.repo_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x: 1\n", encoding="utf-8")
        with pytest.raises(PolicyViolationError, match="forbidden files"):
            gitlab.commit_changes(workspace, str(env.workflow_id), "US-001", "no")


# ----- an unreported cost is unknown, never zero -----------------------------------------------


def test_a_run_whose_harness_reported_no_cost_stores_none_not_zero(
    tmp_path: Path, db: Session
) -> None:
    env = make_run_env(tmp_path, db, harness=ScriptedHarness(cost=None))
    result = run(env)

    assert result.status == "SUCCEEDED", result.error_message
    (execution,) = executions(env)
    assert (execution.input_tokens, execution.output_tokens) == (1200, 80)  # tokens are known
    assert execution.estimated_cost is None
    (run_artefact,) = artefacts_of(env, ArtefactType.ENGINEERING_RUN)
    assert run_artefact.content["spent"]["estimated_cost_usd"] is None


def test_a_failed_run_with_tokens_but_no_reported_cost_stores_none(
    tmp_path: Path, db: Session
) -> None:
    env = make_run_env(tmp_path, db, harness=ScriptedHarness(None, cost=None))
    result = run(env)

    assert result.status == "FAILED"
    (execution,) = executions(env)
    assert execution.input_tokens == 1200
    assert execution.estimated_cost is None
