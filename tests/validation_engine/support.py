"""Shared test doubles for the validation engine: a scripted sandbox and a config builder."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from gtaf_factory.sandbox.models import AppliedLimits, SandboxResult, SandboxSpec, SandboxStatus
from gtaf_factory.sandbox.policies import NetworkMode
from gtaf_factory.validation_engine import ValidationConfig, parse_validation_config

LIMITS = AppliedLimits(
    memory="2g",
    memory_bytes=2 * 1024**3,
    cpus=2,
    pids=256,
    timeout_seconds=300,
    nofile=1024,
    fsize_bytes=1,
    tmpfs_size="256m",
    max_workspace_bytes=1,
)


def sandbox_result(
    status: SandboxStatus = SandboxStatus.COMPLETED,
    exit_code: int | None = 0,
    stdout: str = "",
    stderr: str = "",
    *,
    stdout_truncated: bool = False,
    stderr_truncated: bool = False,
) -> SandboxResult:
    now = datetime.now(UTC)
    return SandboxResult(
        workflow_id="wf",
        run_id="r",
        status=status,
        exit_code=exit_code,
        timed_out=status is SandboxStatus.TIMED_OUT,
        oom_killed=status is SandboxStatus.OOM_KILLED,
        stdout=stdout,
        stderr=stderr,
        stdout_truncated=stdout_truncated,
        stderr_truncated=stderr_truncated,
        started_at=now,
        completed_at=now,
        duration_seconds=1.5,
        container_name="c",
        container_id="abc",
        image="ai-factory-sandbox:0.2.0",
        image_id="sha256:x",
        network_mode=NetworkMode.NONE,
        applied_limits=LIMITS,
        git_read_only=True,
        container_removed=True,
    )


class FakeSandbox:
    """Scripted ``DockerRunner`` stand-in: outcomes are looked up by the command string."""

    def __init__(self, outcomes: dict[str, SandboxResult | Exception] | None = None) -> None:
        self.outcomes = outcomes or {}
        self.specs: list[SandboxSpec] = []
        self.contexts: list[Any] = []

    def run(self, spec: SandboxSpec, *, context: Any = "validation") -> SandboxResult:
        self.specs.append(spec)
        self.contexts.append(context)
        outcome = self.outcomes.get(" ".join(spec.command), sandbox_result())
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    @property
    def commands(self) -> list[str]:
        return [" ".join(s.command) for s in self.specs]


def make_config(*checks: str, default_stop: bool = False) -> ValidationConfig:
    """Config from check lines like ``"lint: ruff check ."`` (extra YAML after ``|``)."""
    items = []
    for check in checks:
        head, _, extra = check.partition("|")
        name, _, command = head.partition(":")
        items.append(f"  - {{name: {name.strip()}, command: '{command.strip()}'{extra}}}")
    text = f"stop_on_failure: {str(default_stop).lower()}\nchecks:\n" + "\n".join(items) + "\n"
    return parse_validation_config(text)


def run_of(*checks: str, outcomes: dict | None = None, **kw: Any):
    """Run the engine over ``checks`` (see ``make_config``) against a scripted sandbox."""
    from pathlib import Path

    from gtaf_factory.validation_engine import run_validation

    return run_validation(Path("."), make_config(*checks, **kw), FakeSandbox(outcomes or {}))


def ci_content(run: Any, **overrides: Any) -> dict[str, Any]:
    """CI_RESULT content for ``run`` (iteration 1 by default), as stored."""
    import uuid

    from gtaf_factory.validation_engine.ci_result import build_ci_result_content

    kwargs: dict[str, Any] = {
        "workflow_id": str(uuid.uuid4()),
        "run_id": "val-test0001",
        "iteration": 1,
        "source_engineering_run_id": str(uuid.uuid4()),
        "source_engineering_run_version": 1,
        "image": None,
        "network_mode": "none",
        "full_logs_artefact_id": str(uuid.uuid4()),
    }
    kwargs.update(overrides)
    return build_ci_result_content(run, **kwargs)


def record_ci(db: Any, workflow: Any, run: Any, iteration: int, *checks: str, outcomes=None):
    """Run the engine over ``checks`` and store the CI result (``run`` = the engineering run)."""
    from pathlib import Path

    from gtaf_factory.validation_engine.recording import run_and_record_validation

    return run_and_record_validation(
        db,
        workflow.workflow_id,
        Path("."),
        make_config(*(checks or ("lint: npm run lint", "test: npm test"))),
        iteration,
        run.artefact_id,
        FakeSandbox(outcomes or {}),
    )


def set_state(db: Any, workflow: Any, state: Any) -> None:
    """Put a workflow in ``state`` directly (test set-up only; the code uses the machine)."""
    workflow.current_state = state
    db.flush()
