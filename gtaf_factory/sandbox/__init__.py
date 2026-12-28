"""Docker sandbox runner: runs untrusted commands in locked-down, disposable containers.

The container never receives GitLab or database credentials and never pushes;
the trusted layer inspects the workspace afterwards and decides what is
committed. See ``docs/architecture.md`` (Docker sandbox).
"""

from gtaf_factory.sandbox.config import SandboxSettings, build_sandbox_policy
from gtaf_factory.sandbox.docker_cli import CliResult, DockerCli
from gtaf_factory.sandbox.docker_runner import DockerRunner
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from gtaf_factory.sandbox.integrity import check_workspace, snapshot_workspace
from gtaf_factory.sandbox.models import (
    AppliedLimits,
    IntegrityFinding,
    IntegrityReport,
    SandboxResult,
    SandboxSpec,
    SandboxStatus,
)
from gtaf_factory.sandbox.policies import NetworkMode, SandboxPolicy
from gtaf_factory.sandbox.reaper import reap_orphaned_containers

__all__ = [
    "AppliedLimits",
    "CliResult",
    "DockerCli",
    "DockerRunner",
    "IntegrityFinding",
    "IntegrityReport",
    "NetworkMode",
    "SandboxError",
    "SandboxFailureCategory",
    "SandboxPolicy",
    "SandboxResult",
    "SandboxSettings",
    "SandboxSpec",
    "SandboxStatus",
    "build_sandbox_policy",
    "check_workspace",
    "reap_orphaned_containers",
    "snapshot_workspace",
]
