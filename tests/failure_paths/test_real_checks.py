"""Real (not mocked) failure checks, recorded as manual verifications in the report.

Opt-in: they only run with ``RUN_REAL_FAILURE_CHECKS=1``, so the normal suite never touches the
network or Docker for them. None of them can change anything or cost money:

* a deliberately invalid GitLab token is sent to the real GitLab API (read-only calls);
* a deliberately invalid OpenRouter key, and a request with a 1 ms timeout, are sent to the real
  provider (no completion is ever produced);
* real Docker: the daemon is made unreachable for one process through ``DOCKER_HOST`` (the real
  daemon is never stopped), and a missing image is asked for.

No real token is used or printed. Nothing is pushed anywhere and no real branch is touched.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy.orm import Session

from gtaf_factory.integrations.gitlab.api_client import GitLabApiClient
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.errors import AuthenticationFailedError
from gtaf_factory.integrations.llm.exceptions import LLMAuthenticationError, LLMTimeoutError
from gtaf_factory.integrations.llm.openrouter import OpenRouterAdapter
from gtaf_factory.integrations.llm.types import LLMMessage, LLMRole
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.sandbox import DockerCli
from tests.engineering.failure_support import assert_failed_cleanly, inject, run
from tests.engineering.run_support import RunEnv, make_run_env

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_REAL_FAILURE_CHECKS") != "1",
    reason="real failure checks are opt-in: set RUN_REAL_FAILURE_CHECKS=1",
)

BOGUS_GITLAB_TOKEN = "glpat-" + "x" * 20
BOGUS_LLM_KEY = "sk-or-v1-" + "0" * 64


def test_real_gitlab_rejects_an_invalid_token_once_and_without_echoing_it() -> None:
    settings = GitLabSettings()
    policy = PolicyEngine.from_directory()
    started = time.monotonic()
    client = GitLabApiClient(
        url=settings.gitlab_url,
        token=SecretStr(BOGUS_GITLAB_TOKEN),
        role="read",
        timeout_seconds=policy.timeout_for("gitlab_api"),
        retry_for=policy.retry_for,
    )

    with pytest.raises(AuthenticationFailedError) as raised:
        client.get_project(settings.require_target_project())

    elapsed = time.monotonic() - started
    assert raised.value.category.value == "GITLAB_AUTH_FAILURE" and raised.value.retryable is False
    assert BOGUS_GITLAB_TOKEN not in str(raised.value) and BOGUS_GITLAB_TOKEN not in repr(
        raised.value.details
    )
    assert elapsed < 20, "an authentication failure must not be retried with backoff"


def adapter(timeout: float, key: str = BOGUS_LLM_KEY) -> OpenRouterAdapter:
    return OpenRouterAdapter(
        api_key=key, default_model="deepseek/deepseek-chat-v3.1", timeout_seconds=timeout
    )


def test_real_openrouter_rejects_an_invalid_key() -> None:
    with pytest.raises(LLMAuthenticationError) as raised:
        adapter(30).complete([LLMMessage(role=LLMRole.USER, content="ping")], max_tokens=1)
    assert BOGUS_LLM_KEY not in str(raised.value)


def test_real_openrouter_request_with_a_tiny_timeout_is_a_timeout() -> None:
    with pytest.raises((LLMTimeoutError, Exception)) as raised:
        adapter(0.001).complete([LLMMessage(role=LLMRole.USER, content="ping")], max_tokens=1)
    assert type(raised.value).__name__ in {"LLMTimeoutError", "LLMConnectionError"}


# ----- real Docker -----


@pytest.fixture()
def real_docker_env(tmp_path: Path, db: Session) -> RunEnv:
    if shutil.which("docker") is None:
        pytest.skip("no docker CLI")
    env = make_run_env(tmp_path, db)
    env.deps.docker_cli = DockerCli(timeout_seconds=20)  # the real CLI, no fake
    return env


def test_real_docker_daemon_unreachable_refuses_the_run_before_anything_happens(
    real_docker_env: RunEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = real_docker_env
    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:9")  # nothing listens here
    _, sleeps = inject(env)
    env.deps.docker_cli = DockerCli(
        timeout_seconds=20
    )  # inject() wrapped the fake; use the real one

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
        started=False,
    )
    assert len(sleeps) == 1  # one bounded retry, then stop


def test_real_docker_missing_image_is_a_config_problem_not_a_retry(real_docker_env: RunEnv) -> None:
    env = real_docker_env
    _, sleeps = inject(env)
    env.deps.docker_cli = DockerCli(timeout_seconds=20)
    env.deps.sandbox_image = "ai-factory-sandbox:does-not-exist-failure-check"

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
    assert sleeps == []


# ----- real GitLab, real git: a rejected push (scratch project only) -----

CONFLICT_FILE_DIR = "ai-factory-smoke"


def test_real_gitlab_rejected_push_is_a_git_conflict_never_forced_and_never_retried() -> None:
    """Two bot clones start the same new ``ai-factory/US-9xxxxx-...`` branch; the second push is
    refused by GitLab as a non-fast-forward. Runs only against a project on
    ``E2E_ALLOWED_PROJECTS`` (the scratch repository), only ever creates one new bot-owned branch,
    and checks that ``main`` and ``dev`` did not move. The branch stays on the scratch project and
    is recorded in the report (sweep it with ``tests/e2e/helpers/sweep_demo_artifacts.py``)."""
    import random
    import uuid

    from gtaf_factory.engineering.guard import assert_disposable_project
    from gtaf_factory.integrations.gitlab.errors import GitLabIntegrationError
    from gtaf_factory.integrations.gitlab.service import GitLabService
    from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager

    settings = GitLabSettings()
    project = settings.require_target_project()
    assert_disposable_project(project)  # refuses anything but the allowlisted scratch project
    engine = PolicyEngine.from_directory()
    service = GitLabService(settings, policy=engine)
    workspaces = WorkspaceManager(settings.factory_workspace_root)
    base = settings.base_branch_override or "main"
    run = uuid.uuid4().hex[:10]
    story_id = f"US-9{random.randint(0, 99999):05d}"
    title = "failure check conflict"
    wf_a, wf_b = f"failcheck-{run}a", f"failcheck-{run}b"

    def protected_shas() -> dict[str, str]:
        return {b: service.get_remote_ref_sha(wf_a, b) for b in (base, "dev")}

    before = protected_shas()

    def prepare(workspaces_ctx, wf: str, name: str):  # type: ignore[no-untyped-def]
        service.clone_repository(workspaces_ctx, depth=1)
        service.checkout_base_branch(workspaces_ctx)
        info = service.create_feature_branch(workspaces_ctx, story_id, title, if_exists="fail")
        target = workspaces_ctx.repo_path / CONFLICT_FILE_DIR / f"failure-check-{run}-{name}.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"failure check {run} {name}\n", encoding="utf-8", newline="\n")
        commit = service.commit_changes(
            workspaces_ctx, wf, story_id, f"failure check {name} [skip ci]"
        )
        return info.name, commit.sha

    with (
        workspaces.create(wf_a, f"{run}a") as ws_a,
        workspaces.create(wf_b, f"{run}b") as ws_b,
    ):
        branch_a, sha_a = prepare(ws_a, wf_a, "a")  # A is ready to push, but has not pushed
        branch_b, sha_b = prepare(ws_b, wf_b, "b")
        assert branch_a == branch_b and branch_a.startswith("ai-factory/US-9")
        pushed = service.push_branch(ws_b)  # B gets there first: the remote branch is B's commit
        assert pushed.sha == sha_b and service.get_remote_ref_sha(wf_b, branch_b) == sha_b

        with pytest.raises(GitLabIntegrationError) as raised:
            service.push_branch(ws_a)  # A is now behind: rejected, and it must not be forced

    error = raised.value
    assert error.category.value in {"GIT_CONFLICT", "BRANCH_ALREADY_EXISTS", "GIT_COMMAND_FAILED"}
    assert error.retryable is False
    # nothing was forced: the remote branch still holds B's commit, not A's
    assert service.get_remote_ref_sha(wf_a, branch_a) == sha_b != sha_a
    # nothing protected moved
    assert protected_shas() == before
    # no credential in the error
    for value in (
        settings.gitlab_read_token,
        settings.gitlab_write_token,
        settings.gitlab_mr_token,
    ):
        assert value.get_secret_value() not in str(error) + repr(error.details)
    print(f"REAL_CONFLICT_RESULT category={error.category.value} branch={branch_a}")
