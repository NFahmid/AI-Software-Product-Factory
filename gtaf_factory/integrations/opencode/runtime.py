"""Where the OpenCode process runs: on the host (debugging, tests) or in the sandbox container.

``OpenCodeHarness`` builds nothing about *where* it runs. A ``Runtime`` turns a task into a
``Launch`` (argument list, environment names, secret values to redact) and then runs it.
``SandboxRuntime`` hands the command to the sandbox runner (``DockerRunner``), so the model
API key is the only credential that reaches the container and the workspace is the only
mount. The runner enforces the wall-clock limit by killing the container itself.

The task text can be far longer than the sandbox allows for a single argument (8192
characters), so the container runtime delivers it as a file in the workspace instead: the
file is git-excluded while it exists and removed afterwards, so it is never part of a
change set.
"""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from pydantic import SecretStr

from gtaf_factory.agents.engineer.models import CodingTask, FailureCategory
from gtaf_factory.integrations.opencode.env import DEFAULT_API_KEY_VARS, opencode_config_env
from gtaf_factory.integrations.opencode.process import ProcessOutcome
from gtaf_factory.sandbox import NetworkMode, SandboxError, SandboxSpec, SandboxStatus
from gtaf_factory.sandbox.errors import SandboxFailureCategory
from gtaf_factory.sandbox.policies import SandboxPolicy

INSTRUCTIONS_DIR = ".ai-factory"
INSTRUCTIONS_FILE = "task.md"
#: Under ``INSTRUCTIONS_DIR``: the copies of the request's files while the coding tool runs.
ATTACHMENTS_DIR = "attachments"
TASK_MESSAGE = (
    "Implement the task described in the attached file {path}. Edit the files in the working "
    "directory directly, including the tests. Do not commit, push or switch branches: version "
    "control is handled outside this session."
)
DEFAULT_MARGIN_SECONDS = 15
_ID_UNSAFE = re.compile(r"[^A-Za-z0-9_\-]")


@dataclass(frozen=True, slots=True)
class Launch:
    """Everything needed to start one OpenCode run (never printed: ``secret_env`` is secret)."""

    argv: list[str]
    cwd: Path
    env_names: list[str]
    secrets: list[str]
    metadata: dict[str, Any]
    # Host runtime: the allowlisted child environment. Sandbox runtime: the secret values only.
    env: dict[str, str] = field(default_factory=dict, repr=False)
    secret_env: dict[str, SecretStr] = field(default_factory=dict, repr=False)


class RuntimeFailure(Exception):
    """The run could not be started or completed for an infrastructure reason."""

    def __init__(self, category: FailureCategory, reason: str) -> None:
        super().__init__(reason)
        self.category = category
        self.reason = reason


class Runtime(Protocol):
    def launch(self, task: CodingTask, workspace: Path) -> Launch: ...

    def run(self, launch: Launch, task: CodingTask, workspace: Path) -> ProcessOutcome: ...


class SandboxRunnerLike(Protocol):
    """The part of ``sandbox.DockerRunner`` the runtime uses."""

    @property
    def policy(self) -> SandboxPolicy: ...

    def run(self, spec: SandboxSpec, *, context: Any = ...) -> Any: ...


def _exclude_locally(workspace: Path, pattern: str) -> None:
    exclude = workspace / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if pattern in {line.strip() for line in existing.splitlines()}:
        return
    prefix = "" if not existing or existing.endswith("\n") else "\n"
    with exclude.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(f"{prefix}{pattern}\n")


def attachment_args(task: CodingTask, root: str) -> list[str]:
    """``--file`` for each attachment, at its place under ``root`` (the repository)."""
    folder = f"{root}/{INSTRUCTIONS_DIR}/{ATTACHMENTS_DIR}"
    return [part for a in task.attachments for part in ("--file", f"{folder}/{a.filename}")]


def _refuse_link(path: Path) -> None:
    # The repository's own content is untrusted: a link here would make this process, which is
    # not sandboxed, write somewhere else.
    if path.is_symlink():
        raise RuntimeFailure(
            FailureCategory.COMMAND_FAILURE, f"{path.name} in the repository is a link"
        )


def stage_attachments(workspace: Path, task: CodingTask) -> None:
    """Write the attachments into the staging folder, which git ignores here. The caller removes
    the folder when the run is over."""
    if not task.attachments:
        return
    _exclude_locally(workspace, f"{INSTRUCTIONS_DIR}/")
    staging = workspace / INSTRUCTIONS_DIR
    folder = staging / ATTACHMENTS_DIR
    for path in (staging, folder):
        _refuse_link(path)
        path.mkdir(exist_ok=True)
    for attachment in task.attachments:
        target = folder / attachment.filename
        _refuse_link(target)
        target.write_bytes(attachment.content)


class SandboxRuntime:
    """Runs ``opencode run`` inside the sandbox container (``harness`` command context)."""

    def __init__(
        self,
        runner: SandboxRunnerLike,
        *,
        image: str | None = None,
        network_mode: NetworkMode = NetworkMode.PROXY,
        margin_seconds: int = DEFAULT_MARGIN_SECONDS,
        api_key_vars: Sequence[str] = DEFAULT_API_KEY_VARS,
        environ: Mapping[str, str] | None = None,
        executable: str = "opencode",
        memory: str | None = None,
    ) -> None:
        self._runner = runner
        self._image = image
        self._memory = memory or None
        self._network_mode = network_mode
        self._margin = margin_seconds
        self._api_key_vars = tuple(api_key_vars)
        self._environ = environ
        self._executable = executable
        self._on_output: Callable[[str], None] | None = None

    @property
    def workspace_mount(self) -> str:
        """Where the workspace is inside the container (paths the agent reports start here)."""
        return self._runner.policy.workspace_mount

    def observe(self, on_line: Callable[[str], None] | None) -> None:
        """Hand the stdout lines of the next runs to ``on_line`` as written (``None``: stop)."""
        self._on_output = on_line

    def _container_timeout(self, task: CodingTask) -> int:
        ceiling = self._runner.policy.effective_timeout_ceiling
        return max(1, min(task.timeout_seconds + self._margin, ceiling))

    def launch(self, task: CodingTask, workspace: Path) -> Launch:
        source = os.environ if self._environ is None else self._environ
        secret_env = {
            name: SecretStr(source[name]) for name in self._api_key_vars if source.get(name)
        }
        if not secret_env:
            raise RuntimeFailure(
                FailureCategory.MODEL_FAILURE,
                f"no model API key in the environment ({', '.join(self._api_key_vars)})",
            )
        mount = self._runner.policy.workspace_mount
        instructions = f"{mount}/{INSTRUCTIONS_DIR}/{INSTRUCTIONS_FILE}"
        argv = [
            self._executable,
            "run",
            "--pure",
            "--dir",
            mount,
            "--format",
            "json",
            f"--model={task.provider}/{task.model}",
            "--file",
            instructions,
            *attachment_args(task, mount),
            "--",
            TASK_MESSAGE.format(path=instructions),
        ]
        timeout = self._container_timeout(task)
        return Launch(
            argv=argv,
            cwd=workspace,
            env_names=sorted(secret_env),
            secrets=[value.get_secret_value() for value in secret_env.values()],
            secret_env=secret_env,
            metadata={
                "command": argv,
                "cwd": str(workspace),
                "env_names": sorted(secret_env),
                "timeout_seconds": task.timeout_seconds,
                "runtime": "sandbox",
                "container_timeout_seconds": timeout,
                "instructions_chars": len(task.instructions),
                "attachments": [a.filename for a in task.attachments],
            },
        )

    def run(self, launch: Launch, task: CodingTask, workspace: Path) -> ProcessOutcome:
        staging = workspace / INSTRUCTIONS_DIR
        try:
            _exclude_locally(workspace, f"{INSTRUCTIONS_DIR}/")
            _refuse_link(staging)
            staging.mkdir(parents=True, exist_ok=True)
            _refuse_link(staging / INSTRUCTIONS_FILE)
            (staging / INSTRUCTIONS_FILE).write_text(task.instructions, encoding="utf-8")
            stage_attachments(workspace, task)
            spec = SandboxSpec(
                workflow_id=_ID_UNSAFE.sub("-", task.workflow_id)[:64],
                run_id=_ID_UNSAFE.sub("-", f"opencode-{task.iteration}-{task.task_id}")[:64],
                workspace_path=workspace,
                command=launch.argv,
                image=self._image,
                env=opencode_config_env(task.provider, task.model),
                secret_env=launch.secret_env,
                timeout_seconds=self._container_timeout(task),
                network_mode=self._network_mode,
                git_read_only=True,
                memory=self._memory,
                on_output=self._on_output,
            )
            try:
                result = self._runner.run(spec, context="harness")
            except SandboxError as exc:
                infrastructure = {
                    SandboxFailureCategory.DOCKER_UNAVAILABLE,
                    SandboxFailureCategory.IMAGE_NOT_FOUND,
                    SandboxFailureCategory.DOCKER_FAILURE,
                    SandboxFailureCategory.TIMEOUT,
                }
                category = (
                    FailureCategory.DOCKER_FAILURE
                    if exc.category in infrastructure
                    else FailureCategory.COMMAND_FAILURE
                )
                raise RuntimeFailure(
                    category, f"sandbox [{exc.category.value}]: {exc.message}"
                ) from None
        finally:
            shutil.rmtree(staging, ignore_errors=True)

        status = result.status
        code = result.exit_code
        if status is SandboxStatus.OOM_KILLED and code in (None, 0):
            code = 137
        stderr = result.stderr
        if status in (SandboxStatus.OOM_KILLED, SandboxStatus.DISK_LIMIT_EXCEEDED):
            stderr = f"{stderr}\nsandbox status: {status.value}".strip()
        return ProcessOutcome(
            returncode=code,
            stdout=result.stdout,
            stderr=stderr,
            timed_out=status is SandboxStatus.TIMED_OUT,
            detail={
                "sandbox_status": status.value,
                "container_name": result.container_name,
                "container_id": result.container_id,
                "container_removed": result.container_removed,
                "image": result.image,
                "image_id": result.image_id,
                "network_mode": result.network_mode.value,
                "git_read_only": result.git_read_only,
                "limits": result.applied_limits.model_dump(),
                "stdout_truncated": result.stdout_truncated,
                "stderr_truncated": result.stderr_truncated,
            },
        )
