"""Sandbox request/result models. None of them can carry docker arguments."""

from __future__ import annotations

import enum
import re
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
)

from gtaf_factory.sandbox.errors import (
    SandboxError,
    SandboxFailureCategory,
    invalid_input,
    policy_violation,
)
from gtaf_factory.sandbox.policies import NetworkMode

ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-]{0,63}")
MAX_COMMAND_ITEMS = 64
MAX_COMMAND_ITEM_LENGTH = 8192
# One path segment of a ``workdir``: no ``..``, no separators, no shell-ish characters.
WORKDIR_SEGMENT_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]*")
MAX_WORKDIR_LENGTH = 256


class SandboxSpec(BaseModel):
    """One sandboxed command. ``extra="forbid"``: there is no field for raw docker args."""

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    workflow_id: str
    run_id: str
    workspace_path: Path
    command: list[str]
    # Directory to run in, relative to the workspace (POSIX, no ".."); None: the workspace root.
    workdir: str | None = None
    image: str | None = None
    env: dict[str, str] = Field(default_factory=dict)
    secret_env: dict[str, SecretStr] = Field(default_factory=dict)
    timeout_seconds: int | None = Field(default=None, gt=0)
    memory: str | None = None
    cpus: float | None = Field(default=None, gt=0)
    #: Processes and threads; up to the policy's ``pids_ceiling``.
    pids: int | None = Field(default=None, gt=0)
    network_mode: NetworkMode | None = None
    git_read_only: bool | None = None
    # An install step (``flutter pub get`` through the install proxy) may write to the image's
    # package cache; every other container, the coding agent included, only reads it. The runner
    # honours this only for a validation-context run on the proxy network.
    cache_writable: bool = False
    command_validator: Callable[[list[str]], None] | None = Field(default=None, exclude=True)
    # Told each line the container writes to stdout while it runs (redacted first), so a person can
    # watch a long run. Observation only: the result still carries the full, bounded output, and
    # whatever this raises is ignored.
    on_output: Callable[[str], None] | None = Field(default=None, exclude=True)

    def __init__(self, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            # Structural problems become a typed INVALID_INPUT; the message lists
            # field locations only, never input values (which may be secrets).
            fields = sorted({".".join(str(p) for p in err["loc"]) for err in exc.errors()})
            raise invalid_input("invalid sandbox spec", fields=fields) from None

    @field_validator("workflow_id", "run_id")
    @classmethod
    def _id(cls, value: str) -> str:
        if not ID_RE.fullmatch(value):
            raise invalid_input("IDs must match ^[A-Za-z0-9][A-Za-z0-9_\\-]{0,63}$", value=value)
        return value

    @field_validator("command")
    @classmethod
    def _command(cls, value: list[str]) -> list[str]:
        if not value:
            raise invalid_input("command must not be empty")
        if len(value) > MAX_COMMAND_ITEMS:
            raise invalid_input(f"command may have at most {MAX_COMMAND_ITEMS} items")
        for item in value:
            if len(item) > MAX_COMMAND_ITEM_LENGTH or "\x00" in item:
                raise invalid_input("command items must be <= 8192 chars and contain no NUL")
        if not value[0].strip():
            raise invalid_input("command[0] must not be blank")
        return list(value)

    @field_validator("workdir")
    @classmethod
    def _workdir(cls, value: str | None) -> str | None:
        if value is None:
            return None
        segments = value.split("/")
        if (
            not value
            or len(value) > MAX_WORKDIR_LENGTH
            or any(seg in {".", ".."} or not WORKDIR_SEGMENT_RE.fullmatch(seg) for seg in segments)
        ):
            raise invalid_input(
                "workdir must be a relative POSIX path without '.' or '..' segments"
            )
        return value

    def run_command_validator(self) -> None:
        """Run the optional allowed-command hook; any failure is a POLICY_VIOLATION."""
        if self.command_validator is None:
            return
        try:
            self.command_validator(list(self.command))
        except SandboxError as exc:
            if exc.category is SandboxFailureCategory.POLICY_VIOLATION:
                raise
            raise policy_violation(f"command rejected: {exc.message}") from None
        except Exception as exc:
            raise policy_violation(
                f"command rejected by validator: {type(exc).__name__}: {exc}"
            ) from None


class SandboxStatus(enum.StrEnum):
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    TIMED_OUT = "TIMED_OUT"
    OOM_KILLED = "OOM_KILLED"
    DISK_LIMIT_EXCEEDED = "DISK_LIMIT_EXCEEDED"


class AppliedLimits(BaseModel):
    model_config = ConfigDict(frozen=True)

    memory: str
    memory_bytes: int
    cpus: float
    pids: int
    timeout_seconds: int
    nofile: int
    fsize_bytes: int
    tmpfs_size: str
    max_workspace_bytes: int


class IntegritySeverity(enum.StrEnum):
    HIGH = "high"
    MEDIUM = "medium"


class IntegrityFinding(BaseModel):
    model_config = ConfigDict(frozen=True)

    severity: IntegritySeverity
    path: str
    reason: str


class IntegrityReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    findings: list[IntegrityFinding] = Field(default_factory=list)
    files_scanned: int = 0
    total_bytes: int = 0

    @property
    def clean(self) -> bool:
        return not self.findings

    def assert_clean(self) -> None:
        if self.findings:
            raise policy_violation(
                "workspace integrity check failed",
                findings=[f.model_dump(mode="json") for f in self.findings[:50]],
                total=len(self.findings),
            )


class SandboxResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    workflow_id: str
    run_id: str
    status: SandboxStatus
    exit_code: int | None
    timed_out: bool
    oom_killed: bool
    stdout: str
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool
    started_at: datetime
    completed_at: datetime
    duration_seconds: float
    container_name: str
    container_id: str
    image: str
    image_id: str
    network_mode: NetworkMode
    applied_limits: AppliedLimits
    git_read_only: bool
    container_removed: bool
    integrity: IntegrityReport | None = None

    @property
    def failure_category(self) -> str | None:
        """Category for the orchestrator: ``None`` when the command succeeded."""
        return {
            SandboxStatus.COMPLETED: None,
            SandboxStatus.FAILED: "COMMAND_FAILED",
            SandboxStatus.TIMED_OUT: "TIMEOUT",
            SandboxStatus.OOM_KILLED: "OOM_KILLED",
            SandboxStatus.DISK_LIMIT_EXCEEDED: "DISK_LIMIT_EXCEEDED",
        }[self.status]
