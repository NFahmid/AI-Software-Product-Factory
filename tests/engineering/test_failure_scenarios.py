"""The eight engineering failure scenarios, end to end.

Real ``GitLabService`` and git against a local bare remote, the real database, a host-executing
sandbox stand-in and a scripted harness, with faults injected at chosen steps and attempts. No
Docker, no network, no model, and no real waiting (sleep is injected).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.agents.engineer.models import CodingStatus, FailureCategory
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.integrations.gitlab.errors import (
    AuthenticationFailedError,
    GitCommandFailedError,
    NetworkError,
    PermissionDeniedError,
    RateLimitedError,
    RepositoryNotFoundError,
)
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from tests.engineering.failure_support import (
    FAKE_GITLAB_TOKEN,
    FAKE_MODEL_KEY,
    artefacts_of,
    assert_failed_cleanly,
    audit_named,
    executions,
    harness_failure,
    inject,
    run,
    run_artefact,
    state_of,
)
from tests.engineering.run_support import (
    BRANCH,
    RunEnv,
    ScriptedHarness,
    git,
    make_run_env,
)

FAILING_TEST = "def test_always_fails():\n    assert False\n"


@pytest.fixture()
def env(tmp_path: Path, db: Session) -> RunEnv:
    return make_run_env(tmp_path, db)


def failed_attempts(result: Any) -> list[dict[str, Any]]:
    return [a for a in result.attempts if a["outcome"] == "failed"]


def no_push(env: RunEnv, before: dict[str, str]) -> None:
    """Nothing reached the remote."""
    assert env.remote_heads() == before


# ===== 1. OpenCode timeout


def test_a_harness_timeout_is_retried_and_the_run_then_succeeds(env: RunEnv) -> None:
    injector, sleeps = inject(env)
    injector.fail(
        "harness",
        harness_failure(
            "OpenCode exceeded the 120s timeout and was killed",
            FailureCategory.TIMEOUT,
            status=CodingStatus.TIMEOUT,
            stdout="partial output",
            input_tokens=50,
            output_tokens=5,
            estimated_cost_usd=0.01,
        ),
    )
    result = run(env)

    assert result.status == "SUCCEEDED", result.error_message
    assert result.retry_count == 1 and sleeps == [1.0]
    harness = [a for a in result.attempts if a["step"] == "harness"]
    assert [(a["step"], a["attempt"], a["outcome"]) for a in harness] == [
        ("harness", 1, "failed"),
        ("harness", 2, "succeeded"),
    ]
    assert harness[0]["category"] == "TIMEOUT" and harness[0]["will_retry"]
    # the failed attempt's tokens and cost count towards the total
    assert result.total_input_tokens == 50 + 1200
    assert result.total_cost_usd == pytest.approx(0.01 + 0.0123)
    assert state_of(env) is WorkflowState.CI_RUNNING
    assert executions(env)[0].retry_count == 1
    assert [e["step"] for e in audit_named(env, "step_retry")] == ["harness"]
    assert env.seeded.workflow.iteration_count == 0


def test_a_harness_that_keeps_timing_out_fails_with_partial_logs_and_no_orphan(
    env: RunEnv,
) -> None:
    injector, sleeps = inject(env)
    injector.always(
        "harness",
        harness_failure(
            "OpenCode exceeded the 120s timeout and was killed",
            FailureCategory.TIMEOUT,
            status=CodingStatus.TIMEOUT,
            stdout="partial output before the kill",
            stderr="partial stderr",
            input_tokens=100,
            output_tokens=10,
            estimated_cost_usd=0.02,
        ),
    )
    before = env.remote_heads()
    result = run(env)

    assert_failed_cleanly(
        env,
        result,
        category="TIMEOUT",
        reason="HARNESS_TIMEOUT",
        retryable=True,
        action="HUMAN_INTERVENTION",  # retries exhausted: a human decides
        needs_human=True,
        retries=1,  # TIMEOUT: two attempts in the policy
        exhausted=True,
    )
    assert len(sleeps) == 1
    (logs,) = artefacts_of(env, ArtefactType.CODE_EXECUTION_RESULT)
    assert "partial output before the kill" in logs.content["logs"]["harness_stdout"]
    assert result.total_input_tokens == 200 and result.total_cost_usd == pytest.approx(0.04)
    no_push(env, before)
    execution = executions(env)[0]
    assert execution.input_tokens == 200 and float(execution.estimated_cost or 0) == pytest.approx(
        0.04
    )


# ===== 2. model failure


def test_rate_limits_are_retried_with_backoff_until_the_provider_recovers(env: RunEnv) -> None:
    injector, sleeps = inject(env)
    injector.fail(
        "harness",
        harness_failure(
            "OpenCode exited 1: APIError (HTTP 429): rate limit",
            input_tokens=100,
            estimated_cost_usd=0.005,
        ),
        times=2,
    )
    result = run(env)
    assert result.status == "SUCCEEDED" and result.retry_count == 2
    assert sleeps == [2.0, 4.0]  # RATE_LIMITED backs off from 2 s in the policy
    assert result.total_input_tokens == 200 + 1200  # both failed attempts cost tokens
    assert all(a["reason"] == "RATE_LIMIT" for a in failed_attempts(result))


def test_rate_limits_that_never_clear_escalate_after_three_attempts(env: RunEnv) -> None:
    injector, _ = inject(env)
    injector.always("harness", harness_failure("OpenCode exited 1: APIError (HTTP 429): slow"))
    result = run(env)
    assert_failed_cleanly(
        env,
        result,
        category="MODEL_FAILURE",
        reason="RATE_LIMIT",
        retryable=True,
        action="HUMAN_INTERVENTION",
        needs_human=True,
        retries=2,
        exhausted=True,
    )
    assert injector.calls["harness"] == 3  # the harness policy: three attempts


@pytest.mark.parametrize(
    ("text", "reason", "action"),
    [
        ("OpenCode exited 1: APIError (HTTP 401): Invalid API key", "AUTH", "FIX_CONFIG"),
        (
            "OpenCode exited 1: APIError (HTTP 402): Budget pool quota exhausted",
            "QUOTA_EXHAUSTED",
            "FIX_CONFIG",
        ),
        ("ProviderModelNotFoundError: model not found", "INVALID_MODEL", "FIX_CONFIG"),
        (
            "no model API key in the environment (OPENROUTER_API_KEY)",
            "MISSING_API_KEY",
            "FIX_CONFIG",
        ),
    ],
    ids=["auth", "quota", "invalid-model", "no-key"],
)
def test_model_failures_that_a_retry_cannot_fix_stop_at_once(
    env: RunEnv, text: str, reason: str, action: str
) -> None:
    injector, sleeps = inject(env)
    injector.always("harness", harness_failure(text))
    result = run(env)
    assert_failed_cleanly(
        env,
        result,
        category="MODEL_FAILURE",
        reason=reason,
        retryable=False,
        action=action,
        needs_human=True,  # nobody but a human can fix a key, a quota or a model name
    )
    assert injector.calls["harness"] == 1 and sleeps == []


def test_a_temporary_provider_error_is_retried(env: RunEnv) -> None:
    injector, _ = inject(env)
    injector.fail(
        "harness",
        harness_failure("UnknownError: Type validation failed: Value: null."),
    )
    result = run(env)
    assert result.status == "SUCCEEDED" and result.retry_count == 1
    assert failed_attempts(result)[0]["reason"] == "PROVIDER_UNAVAILABLE"


def test_the_model_key_and_request_headers_never_reach_any_record(
    env: RunEnv, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", FAKE_MODEL_KEY)
    injector, _ = inject(env, secrets=True)
    leaky = (
        f"APIError (HTTP 401) Invalid API key: Authorization: Bearer {FAKE_MODEL_KEY} "
        f"x-api-key={FAKE_MODEL_KEY}"
    )
    injector.always("harness", harness_failure(leaky, stdout=leaky, stderr=leaky))
    with caplog.at_level("DEBUG"):
        result = run(env)
    assert result.status == "FAILED"
    everything = _everything_stored(env, result) + caplog.text
    assert FAKE_MODEL_KEY not in everything
    assert "Bearer " + FAKE_MODEL_KEY not in everything


# ===== 3. invalid execution result


def test_success_with_a_failing_exit_code_is_an_invalid_result_and_escalates(env: RunEnv) -> None:
    injector, _ = inject(env)

    def inconsistent(task: Any, workspace: Path, inner: Any) -> Any:
        real = inner.run(task, workspace)
        return real.model_copy(update={"exit_code": 3})

    injector.always("harness", inconsistent)
    before = env.remote_heads()
    result = run(env)
    assert_failed_cleanly(
        env,
        result,
        category="INVALID_RESULT",
        reason="INCONSISTENT_RESULT",
        retryable=True,
        action="HUMAN_INTERVENTION",
        needs_human=True,
        retries=1,  # INVALID_RESULT: two attempts
        exhausted=True,
    )
    assert "exit code 3" in result.failure["message"]  # type: ignore[index]
    no_push(env, before)


def test_a_changed_files_list_that_disagrees_with_git_is_an_invalid_result(env: RunEnv) -> None:
    env.harness._reported = ["claimed_but_not_changed.py"]  # the harness lies about its files
    result = run(env)
    assert result.failure is not None
    assert (result.failure["category"], result.failure["reason"]) == (
        "INVALID_RESULT",
        "INCONSISTENT_RESULT",
    )
    assert "claimed_but_not_changed.py" in result.failure["message"]
    assert result.pushed is False and result.commit_sha is None


def test_git_is_the_source_of_truth_and_a_retry_starts_from_a_clean_workspace(
    env: RunEnv,
) -> None:
    injector, _ = inject(env)

    def messy(task: Any, workspace: Path, inner: Any) -> Any:
        real = inner.run(task, workspace)  # writes the feature files...
        (workspace / "junk.txt").write_text("left behind by a broken attempt\n", encoding="utf-8")
        return real.model_copy(update={"exit_code": 7})  # ...but reports nonsense

    injector.fail("harness", messy)
    result = run(env)

    assert result.status == "SUCCEEDED" and result.retry_count == 1
    assert result.changed_files == ["app.py", "test_app.py"]  # junk.txt did not survive
    tree = git(env.bare, "ls-tree", "-r", "--name-only", BRANCH)
    assert "junk.txt" not in tree.splitlines()
    assert failed_attempts(result)[0]["reason"] == "INCONSISTENT_RESULT"


# ===== 4. Docker failure


def daemon_down() -> SandboxError:
    return SandboxError(SandboxFailureCategory.DOCKER_UNAVAILABLE, "cannot connect to the daemon")


def test_a_daemon_that_is_briefly_down_at_pre_flight_is_retried(env: RunEnv) -> None:
    injector, sleeps = inject(env)
    injector.fail("docker.info", daemon_down())
    result = run(env)
    assert result.status == "SUCCEEDED" and result.retry_count == 1
    assert sleeps == [1.0] and failed_attempts(result)[0]["step"] == "preflight"


def test_a_daemon_that_stays_down_refuses_the_run_without_touching_the_workflow(
    env: RunEnv,
) -> None:
    injector, _ = inject(env)
    injector.always("docker.info", daemon_down())
    result = run(env)
    assert_failed_cleanly(
        env,
        result,
        category="DOCKER_FAILURE",
        reason="DAEMON_UNAVAILABLE",
        retryable=True,
        action="HUMAN_INTERVENTION",
        needs_human=True,
        retries=1,  # DOCKER_UNAVAILABLE: two attempts
        exhausted=True,
        started=False,
    )
    assert "daemon" in result.failure["message"]  # type: ignore[index]


def test_a_missing_image_is_a_config_problem_not_a_retry(env: RunEnv) -> None:
    env.docker.image = None
    injector, sleeps = inject(env)
    result = run(env)
    assert_failed_cleanly(
        env,
        result,
        category="DOCKER_FAILURE",
        reason="IMAGE_MISSING",
        retryable=False,
        action="FIX_CONFIG",
        needs_human=True,
        started=False,
    )
    assert sleeps == [] and "image" in result.failure["message"]  # type: ignore[index]


def test_a_container_crash_in_a_test_run_is_retried_then_succeeds(env: RunEnv) -> None:
    injector, _ = inject(env)
    injector.fail(
        "sandbox.baseline", SandboxError(SandboxFailureCategory.DOCKER_FAILURE, "container exited")
    )
    result = run(env)
    assert result.status == "SUCCEEDED" and result.retry_count == 1
    assert failed_attempts(result)[0]["reason"] == "CONTAINER_CRASHED"


def test_a_daemon_that_dies_during_the_baseline_fails_the_run_and_the_workflow(env: RunEnv) -> None:
    injector, _ = inject(env)
    injector.always("sandbox.baseline", daemon_down())
    result = run(env)
    assert_failed_cleanly(
        env,
        result,
        category="DOCKER_FAILURE",
        reason="DAEMON_UNAVAILABLE",
        retryable=True,
        action="HUMAN_INTERVENTION",
        needs_human=True,
        retries=1,
        exhausted=True,
        execution=False,  # the agent had not started
    )


def test_an_oom_kill_is_detected_and_not_retried(env: RunEnv) -> None:
    injector, sleeps = inject(env)
    injector.always(
        "harness",
        harness_failure(
            "OpenCode exited 137",
            FailureCategory.COMMAND_FAILURE,
            exit_code=137,
            stderr="Killed\nsandbox status: OOM_KILLED",
        ),
    )
    result = run(env)
    assert_failed_cleanly(
        env,
        result,
        category="DOCKER_FAILURE",
        reason="OOM_KILLED",
        retryable=False,
        action="FIX_CONFIG",
        needs_human=True,
    )
    assert injector.calls["harness"] == 1 and sleeps == []


def test_leftover_containers_are_swept_at_the_start_and_the_end(env: RunEnv) -> None:
    wf = str(env.workflow_id)
    env.docker.rows = [{"Names": f"ai-factory-{wf}-older-run-baseline-ab12cd34"}]
    result = run(env)
    assert result.status == "SUCCEEDED"
    sweeps = audit_named(env, "orphan_sweep")
    assert sweeps and sweeps[0]["when"] == "start"
    assert any(call.startswith("remove:ai-factory-") for call in env.docker.calls)


def test_a_container_that_cannot_be_removed_is_reported_and_never_hidden(env: RunEnv) -> None:
    wf = str(env.workflow_id)
    env.docker.rows = [{"Names": f"ai-factory-{wf}-stuck-container"}]
    injector, _ = inject(env)
    injector.always("docker.remove", RuntimeError("container is stuck"))
    result = run(env)
    assert result.status == "SUCCEEDED"  # the work itself succeeded and stays so
    assert result.cleanup["container_cleanup_failed"] is True
    sweeps = audit_named(env, "orphan_sweep")
    assert sweeps and sweeps[0]["failed"] == [f"ai-factory-{wf}-stuck-container"]


# ===== 5. git conflict


def _diverge_remote(env: RunEnv) -> None:
    """Someone else pushes to the feature branch while the run works (the remote moves on)."""
    clone = env.tmp_path / "other-clone"
    subprocess.run(
        ["git", "clone", "-q", str(env.bare), str(clone)], check=True, capture_output=True
    )
    identity = ["-c", "user.name=other", "-c", "user.email=other@example.invalid"]
    subprocess.run(["git", *identity, "checkout", "-q", "-b", BRANCH], cwd=clone, check=True)
    (clone / "theirs.txt").write_text("someone else's work\n", encoding="utf-8")
    subprocess.run(["git", *identity, "add", "-A"], cwd=clone, check=True)
    subprocess.run(["git", *identity, "commit", "-q", "-m", "theirs"], cwd=clone, check=True)
    subprocess.run(
        ["git", "push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}"],
        cwd=clone,
        check=True,
        capture_output=True,
    )


def test_a_rejected_push_is_never_forced_retried_or_pushed_under_another_name(env: RunEnv) -> None:
    injector, sleeps = inject(env)
    injector.fail("gitlab.push_branch", lambda: _diverge_remote(env))  # side effect, no fault
    main_before = env.remote_heads()["main"]
    result = run(env)

    assert_failed_cleanly(
        env,
        result,
        category="GIT_CONFLICT",
        reason="PUSH_REJECTED",
        retryable=False,
        action="HUMAN_INTERVENTION",
        needs_human=True,
    )
    assert injector.calls["gitlab.push_branch"] == 1 and sleeps == []  # not retried
    heads = env.remote_heads()
    assert set(heads) == {"main", BRANCH}  # no fallback branch was created
    assert heads["main"] == main_before
    assert heads[BRANCH] != result.commit_sha  # the remote keeps *their* commit: nothing forced
    assert git(env.bare, "show", f"{BRANCH}:theirs.txt").startswith("someone else")
    # the local commit and its patch survive as evidence
    assert result.commit_sha
    (logs,) = artefacts_of(env, ArtefactType.CODE_EXECUTION_RESULT)
    assert "def reschedule" in logs.content["patch"]
    assert run_artefact(env).content["commit_sha"] == result.commit_sha
    assert result.patch_preserved is True


def test_a_transient_clone_error_is_retried_from_a_clean_checkout(env: RunEnv) -> None:
    injector, sleeps = inject(env)
    injector.fail("gitlab.clone_repository", NetworkError("connection reset"), times=2)
    result = run(env)
    assert result.status == "SUCCEEDED" and result.retry_count == 2
    assert sleeps == [1.0, 2.0]
    assert [a["step"] for a in result.attempts].count("clone") == 3


def test_a_clone_that_fails_for_good_is_reported_with_the_workflow_failed(env: RunEnv) -> None:
    injector, _ = inject(env)
    injector.always("gitlab.clone_repository", GitCommandFailedError("fatal: clone failed"))
    result = run(env)
    assert_failed_cleanly(
        env,
        result,
        category="GIT_CONFLICT",
        reason="CLONE_FAILED",
        retryable=False,
        action="HUMAN_INTERVENTION",
        needs_human=True,
        execution=False,
    )


def test_a_taken_branch_and_a_taken_fallback_are_a_clear_early_failure(env: RunEnv) -> None:
    git(env.bare, "branch", BRANCH, "main")
    git(env.bare, "branch", f"{BRANCH}-{str(env.workflow_id)[:8]}", "main")
    heads_before = env.remote_heads()
    result = run(env)
    assert_failed_cleanly(
        env,
        result,
        category="GIT_CONFLICT",
        reason="BRANCH_EXISTS",
        retryable=False,
        action="HUMAN_INTERVENTION",
        needs_human=True,
        started=False,
    )
    assert env.remote_heads() == heads_before  # untouched, not deleted, not replaced


# ===== 6. GitLab authentication / permission


def test_an_invalid_gitlab_token_is_not_retried_and_leaks_nothing(env: RunEnv) -> None:
    injector, sleeps = inject(env, secrets=True)
    injector.always(
        "gitlab.verify_repository",
        AuthenticationFailedError(f"401 Unauthorized for token {FAKE_GITLAB_TOKEN}"),
    )
    result = run(env)
    assert_failed_cleanly(
        env,
        result,
        category="GITLAB_AUTH",
        reason="TOKEN_INVALID",
        retryable=False,
        action="FIX_CONFIG",
        needs_human=True,
        started=False,
    )
    assert sleeps == [] and FAKE_GITLAB_TOKEN not in _everything_stored(env, result)


def test_a_permission_failure_at_push_time_preserves_the_work(env: RunEnv) -> None:
    injector, _ = inject(env, secrets=True)
    injector.always(
        "gitlab.push_branch", PermissionDeniedError(f"403 for {FAKE_GITLAB_TOKEN}: forbidden")
    )
    before = env.remote_heads()
    result = run(env)
    assert_failed_cleanly(
        env,
        result,
        category="GITLAB_AUTH",
        reason="PERMISSION_DENIED",
        retryable=False,
        action="FIX_CONFIG",
        needs_human=True,
    )
    assert injector.calls["gitlab.push_branch"] == 1
    assert result.commit_sha and result.patch_preserved
    assert FAKE_GITLAB_TOKEN not in _everything_stored(env, result)
    no_push(env, before)


def test_a_missing_project_is_a_config_problem(env: RunEnv) -> None:
    injector, _ = inject(env)
    injector.always("gitlab.verify_repository", RepositoryNotFoundError("404 project not found"))
    result = run(env)
    assert_failed_cleanly(
        env,
        result,
        category="GITLAB_AUTH",
        reason="PROJECT_NOT_FOUND",
        retryable=False,
        action="FIX_CONFIG",
        needs_human=True,
        started=False,
    )


def test_temporary_gitlab_api_errors_at_pre_flight_are_retried(env: RunEnv) -> None:
    injector, sleeps = inject(env)
    injector.fail("gitlab.verify_repository", RateLimitedError("429 slow down"), times=2)
    result = run(env)
    assert result.status == "SUCCEEDED" and result.retry_count == 2 and len(sleeps) == 2


# ===== 7. no changes


def test_no_changes_commits_nothing_pushes_nothing_and_is_not_retried(
    tmp_path: Path, db: Session
) -> None:
    env = make_run_env(tmp_path, db, harness=ScriptedHarness(files={}))
    injector, sleeps = inject(env)
    before = env.remote_heads()
    result = run(env)
    assert_failed_cleanly(
        env,
        result,
        category="NO_CHANGES",
        reason="UNSPECIFIED",
        retryable=False,
        action="HUMAN_INTERVENTION",
        needs_human=True,
    )
    assert len(env.harness.calls) == 1 and sleeps == []  # one attempt: same task, same result
    assert result.commit_sha is None and result.pushed is False
    assert "unchanged" in result.failure["message"]  # type: ignore[index]
    no_push(env, before)


def test_a_harness_that_reports_no_changes_is_handled_the_same_way(env: RunEnv) -> None:
    injector, _ = inject(env)
    injector.always(
        "harness",
        harness_failure(
            "OpenCode exited 0 but the workspace is unchanged",
            FailureCategory.NO_CHANGES,
            status=CodingStatus.NO_CHANGES,
        ),
    )
    result = run(env)
    assert_failed_cleanly(
        env,
        result,
        category="NO_CHANGES",
        reason="UNSPECIFIED",
        retryable=False,
        action="HUMAN_INTERVENTION",
        needs_human=True,
    )
    assert injector.calls["harness"] == 1


# ===== 8. command failure


def test_a_failing_baseline_is_the_repositorys_fault_not_the_agents(
    tmp_path: Path, db: Session
) -> None:
    env = make_run_env(tmp_path, db, repo_overrides={"test_app.py": FAILING_TEST})
    result = run(env)
    assert_failed_cleanly(
        env,
        result,
        category="COMMAND_FAILURE",
        reason="BASELINE_FAILING",
        retryable=False,
        action="FIX_CONFIG",
        needs_human=True,
        execution=False,
    )
    assert env.harness.calls == []  # the agent never ran
    assert result.failed_phase == "baseline"


def test_failing_post_run_tests_keep_the_diff_and_push_nothing(env: RunEnv) -> None:
    env.harness._files = lambda ws: {
        "app.py": (ws / "app.py").read_text(encoding="utf-8") + "\n\ndef broken():\n    return 1\n",
        "test_app.py": (ws / "test_app.py").read_text(encoding="utf-8") + "\n" + FAILING_TEST,
    }
    before = env.remote_heads()
    result = run(env)
    assert_failed_cleanly(
        env,
        result,
        category="COMMAND_FAILURE",
        reason="POST_RUN_TESTS_FAILING",
        retryable=False,
        action="HUMAN_INTERVENTION",
        needs_human=True,
    )
    assert result.patch_preserved is True and result.commit_sha is None
    (logs,) = artefacts_of(env, ArtefactType.CODE_EXECUTION_RESULT)
    assert "def broken" in logs.content["patch"]
    assert (
        "AssertionError" in logs.content["logs"]["post_run"]
        or "assert False" in logs.content["logs"]["post_run"]
    )
    no_push(env, before)


def test_a_failing_harness_command_is_reported_with_its_output_tail(env: RunEnv) -> None:
    injector, _ = inject(env)
    injector.always(
        "harness",
        harness_failure(
            "OpenCode exited 2: segfault",
            FailureCategory.COMMAND_FAILURE,
            exit_code=2,
            stderr="x" * 10_000 + "THE-END",
        ),
    )
    result = run(env)
    assert_failed_cleanly(
        env,
        result,
        category="COMMAND_FAILURE",
        reason="HARNESS_COMMAND_FAILING",
        retryable=False,
        action="HUMAN_INTERVENTION",
        needs_human=True,
    )
    tail = result.failure["diagnostics"]["stderr_tail"]  # type: ignore[index]
    assert tail.endswith("THE-END") and len(tail) <= 2100  # size-limited tail


# ----- helper


def _everything_stored(env: RunEnv, result: Any) -> str:
    """All text a run could have stored or returned, for secret scans."""
    from tests.engineering.failure_support import audit_events, checkpoints

    parts: list[str] = [result.model_dump_json()]
    for artefact in ArtefactService_for(env):
        parts.append(str(artefact.content))
    parts += [str(e.event_metadata) for e in audit_events(env)]
    parts += [f"{c.error_message} {c.orchestrator_context}" for c in checkpoints(env)]
    parts += [str(x.error_message) for x in executions(env)]
    evidence = env.deps.evidence_dir
    if evidence is not None and evidence.exists():
        parts += [p.read_text(encoding="utf-8") for p in evidence.glob("*.json")]
    return "\n".join(parts)


def ArtefactService_for(env: RunEnv) -> list[Any]:  # noqa: N802 - reads like a fixture
    from gtaf_factory.orchestrator.artefacts.service import ArtefactService

    return ArtefactService(env.db).get_for_workflow(env.workflow_id)
