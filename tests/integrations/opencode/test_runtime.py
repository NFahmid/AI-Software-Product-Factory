"""``SandboxRuntime``: how OpenCode is launched in the container (no Docker needed)."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from gtaf_factory.agents.engineer.models import CodingStatus, CodingTask, FailureCategory
from gtaf_factory.integrations.opencode import OpenCodeHarness
from gtaf_factory.integrations.opencode.runtime import (
    INSTRUCTIONS_DIR,
    INSTRUCTIONS_FILE,
    RuntimeFailure,
    SandboxRuntime,
)
from gtaf_factory.sandbox import SandboxError, SandboxSpec, SandboxStatus
from gtaf_factory.sandbox.docker_runner import DockerRunner
from gtaf_factory.sandbox.errors import SandboxFailureCategory
from gtaf_factory.sandbox.models import AppliedLimits, SandboxResult
from gtaf_factory.sandbox.policies import NetworkMode, SandboxPolicy
from tests.sandbox.unit.conftest import ENGINE, FakeCli, FakeClock, Scenario, settings_from

KEY = "sk-or-v1-0123456789abcdef0123456789abcdef"
ENVIRON = {"OPENROUTER_API_KEY": KEY, "GITLAB_WRITE_TOKEN": "glpat-" + "notforthecontainer1234"}


def make_task(**overrides: Any) -> CodingTask:
    values: dict[str, Any] = {
        "task_id": "t1",
        "workflow_id": "wf-1",
        "story_id": "US-001",
        "design_id": "DS-001",
        "instructions": "Implement it.\n" * 5000,  # far beyond one sandbox argument (8192)
        "acceptance_criteria": ["it works"],
        "design_spec_ref": "artefact:x@v1",
        "model": "deepseek/some-model",
        "provider": "openrouter",
        "timeout_seconds": 120,
    }
    values.update(overrides)
    return CodingTask(**values)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "ws-root" / "wf-1" / "run-1" / "repo"
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    (path / "README.md").write_text("demo\n", encoding="utf-8")
    return path


class RecordingRunner:
    """Stand-in for ``DockerRunner``: records the spec and what the container would see."""

    def __init__(
        self,
        repo: Path,
        *,
        status: SandboxStatus = SandboxStatus.COMPLETED,
        error: SandboxError | None = None,
        timeout_ceiling: int = 1800,
    ) -> None:
        self.policy = SandboxPolicy(
            workspace_root=repo.parents[2], timeout_ceiling_seconds=timeout_ceiling
        )
        self.specs: list[SandboxSpec] = []
        self.contexts: list[str] = []
        self.seen_instructions: str | None = None
        self.seen_status: str = ""
        self._repo = repo
        self._status = status
        self._error = error

    def run(self, spec: SandboxSpec, *, context: Any = "validation") -> SandboxResult:
        self.specs.append(spec)
        self.contexts.append(context)
        staged = self._repo / INSTRUCTIONS_DIR / INSTRUCTIONS_FILE
        self.seen_instructions = staged.read_text(encoding="utf-8") if staged.exists() else None
        self.seen_status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=self._repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        if self._error is not None:
            raise self._error
        now = datetime.now(UTC)
        return SandboxResult(
            workflow_id=spec.workflow_id,
            run_id=spec.run_id,
            status=self._status,
            exit_code=0 if self._status is SandboxStatus.COMPLETED else 137,
            timed_out=self._status is SandboxStatus.TIMED_OUT,
            oom_killed=self._status is SandboxStatus.OOM_KILLED,
            stdout='{"type":"text"}\n',
            stderr="",
            stdout_truncated=False,
            stderr_truncated=False,
            started_at=now,
            completed_at=now,
            duration_seconds=1.0,
            container_name="ai-factory-wf-1-x",
            container_id="0123456789ab",
            image="ai-factory-sandbox:0.2.0",
            image_id="sha256:" + "ab" * 32,
            network_mode=spec.network_mode or NetworkMode.NONE,
            applied_limits=AppliedLimits(
                memory="2g",
                memory_bytes=2 * 1024**3,
                cpus=2.0,
                pids=256,
                timeout_seconds=spec.timeout_seconds or 600,
                nofile=1024,
                fsize_bytes=512 * 1024**2,
                tmpfs_size="256m",
                max_workspace_bytes=1024**3,
            ),
            git_read_only=bool(spec.git_read_only),
            container_removed=True,
        )


def runtime(runner: Any, **kwargs: Any) -> SandboxRuntime:
    return SandboxRuntime(runner, environ=ENVIRON, **kwargs)


# ----- launch -----------------------------------------------------------------------------


def test_launch_builds_a_short_argv_and_keeps_the_key_out_of_it(repo: Path) -> None:
    launch = runtime(RecordingRunner(repo)).launch(make_task(), repo)

    assert launch.argv[:4] == ["opencode", "run", "--pure", "--dir"]
    assert "--model=openrouter/deepseek/some-model" in launch.argv
    assert max(len(arg) for arg in launch.argv) < 8192  # the task text is not an argument
    assert "Implement it." not in " ".join(launch.argv)
    assert KEY not in str(launch.metadata) and KEY not in " ".join(launch.argv)
    assert launch.env_names == ["OPENROUTER_API_KEY"] and launch.secrets == [KEY]
    assert set(launch.secret_env) == {"OPENROUTER_API_KEY"}  # and nothing from GITLAB_*


def test_a_missing_api_key_is_a_model_failure(repo: Path) -> None:
    with pytest.raises(RuntimeFailure) as exc:
        SandboxRuntime(RecordingRunner(repo), environ={}).launch(make_task(), repo)
    assert exc.value.category is FailureCategory.MODEL_FAILURE


@pytest.mark.parametrize(
    ("task_timeout", "ceiling", "expected"),
    [(120, 1800, 135), (600, 600, 600), (1790, 1800, 1800)],
)
def test_container_timeout_is_the_task_timeout_plus_a_margin_within_the_ceiling(
    repo: Path, task_timeout: int, ceiling: int, expected: int
) -> None:
    runner = RecordingRunner(repo, timeout_ceiling=ceiling)
    runtime(runner).launch(make_task(timeout_seconds=task_timeout), repo)
    harness = OpenCodeHarness(runtime=runtime(runner))
    harness.run(make_task(timeout_seconds=task_timeout), repo)

    assert runner.specs[0].timeout_seconds == expected


# ----- run --------------------------------------------------------------------------------


def test_run_delivers_the_task_as_a_git_excluded_file_and_removes_it(repo: Path) -> None:
    runner = RecordingRunner(repo)
    task = make_task()
    result = OpenCodeHarness(runtime=runtime(runner)).run(task, repo)

    assert runner.seen_instructions == task.instructions
    assert INSTRUCTIONS_DIR not in runner.seen_status  # excluded: never part of a change set
    assert not (repo / INSTRUCTIONS_DIR).exists()  # and removed afterwards
    spec = runner.specs[0]
    assert runner.contexts == ["harness"]
    assert spec.network_mode is NetworkMode.PROXY and spec.git_read_only is True
    assert spec.workspace_path == repo
    assert set(spec.secret_env) == {"OPENROUTER_API_KEY"}
    assert set(spec.env) == {"OPENCODE_CONFIG_CONTENT"}  # the permission rules, nothing else
    assert result.raw_metadata["runtime"] == "sandbox"
    assert result.raw_metadata["network_mode"] == "proxy"
    assert KEY not in result.stdout + result.stderr + str(result.raw_metadata)


@pytest.mark.parametrize(("memory", "expected"), [(None, None), ("", None), ("3g", "3g")])
def test_the_coding_container_asks_for_the_configured_memory_only(
    repo: Path, memory: str | None, expected: str | None
) -> None:
    runner = RecordingRunner(repo)
    OpenCodeHarness(runtime=runtime(runner, memory=memory)).run(make_task(), repo)

    assert runner.specs[0].memory == expected  # None: the policy's default limit


def test_the_instructions_file_is_removed_when_the_runner_fails(repo: Path) -> None:
    error = SandboxError(SandboxFailureCategory.DOCKER_UNAVAILABLE, "docker is not running")
    runner = RecordingRunner(repo, error=error)
    result = OpenCodeHarness(runtime=runtime(runner)).run(make_task(), repo)

    assert not (repo / INSTRUCTIONS_DIR).exists()
    assert result.status is CodingStatus.FAILED
    assert result.failure_category is FailureCategory.DOCKER_FAILURE
    assert "docker is not running" in (result.failure_reason or "")


def test_a_policy_refusal_is_a_command_failure(repo: Path) -> None:
    error = SandboxError(SandboxFailureCategory.POLICY_VIOLATION, "command not allowed")
    result = OpenCodeHarness(runtime=runtime(RecordingRunner(repo, error=error))).run(
        make_task(), repo
    )
    assert result.failure_category is FailureCategory.COMMAND_FAILURE


def test_a_container_timeout_is_a_timeout_result(repo: Path) -> None:
    runner = RecordingRunner(repo, status=SandboxStatus.TIMED_OUT)
    result = OpenCodeHarness(runtime=runtime(runner)).run(make_task(), repo)

    assert result.status is CodingStatus.TIMEOUT
    assert result.failure_category is FailureCategory.TIMEOUT
    assert result.raw_metadata["sandbox_status"] == "TIMED_OUT"


def test_an_oom_kill_is_reported(repo: Path) -> None:
    runner = RecordingRunner(repo, status=SandboxStatus.OOM_KILLED)
    result = OpenCodeHarness(runtime=runtime(runner)).run(make_task(), repo)

    assert result.status is CodingStatus.FAILED and result.exit_code == 137
    assert "OOM_KILLED" in result.stderr


# ----- the docker create arguments the real runner builds for it --------------------------


def test_docker_create_arguments_for_the_harness_run(repo: Path) -> None:
    policy = SandboxPolicy(
        workspace_root=repo.parents[2],
        watchdog_interval_seconds=2.0,
        allowed_secret_env_names=frozenset({"OPENROUTER_API_KEY"}),
    )
    clock = FakeClock()
    cli = FakeCli(Scenario(exit_after=2), clock)
    runner = DockerRunner(ENGINE, cli=cli, clock=clock, settings=settings_from(policy))
    task = make_task()

    OpenCodeHarness(runtime=runtime(runner)).run(task, repo)

    (args,) = [a for op, a in cli.calls if op == "create"]
    line = " ".join(args)
    # Only the workspace is mounted (plus its .git, read-only); nothing from the host else.
    mounts = [args[i + 1] for i, a in enumerate(args) if a == "--mount"]
    assert len(mounts) == 2
    assert f"source={repo}," in mounts[0] and "target=/workspace" in mounts[0]
    assert mounts[1].endswith(("readonly,bind-propagation=rprivate",))
    assert "target=/workspace/.git" in mounts[1]
    assert "-v" not in args and "--volume" not in args and "--privileged" not in args
    # Non-root, locked down, limited, on the restricted network, destroyed afterwards.
    for flag in ("--read-only", "--cap-drop ALL", "--security-opt no-new-privileges"):
        assert flag in line
    assert "--user 10001:10001" in line or "--user " in line
    assert "--pids-limit 256" in line and "--memory 2147483648" in line and "--cpus 2" in line
    assert "--network ai-factory-sandbox-net" in line
    assert "--network host" not in line and "--network bridge" not in line
    assert cli.removed  # the container is removed again
    # Environment: the key by name only (its value travels in the docker CLI's own
    # environment), the proxy settings, nothing else secret.
    env_flags = [args[i + 1] for i, a in enumerate(args) if a == "-e"]
    assert "OPENROUTER_API_KEY" in env_flags
    assert not [e for e in env_flags if e.startswith(("GITLAB", "DATABASE", "OPENROUTER_API_KEY="))]
    assert KEY not in line
    assert any(e.startswith("HTTPS_PROXY=") for e in env_flags)
    create_secrets = [env for op, env in cli.secret_envs if op == "create"]
    assert {name for env in create_secrets for name in env} == {"OPENROUTER_API_KEY"}
    # The task text is delivered as a file, not on the command line.
    assert "Implement it." not in line
