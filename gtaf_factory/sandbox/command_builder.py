"""Builds the ``docker create`` argument list and verifies it is safe.

The hardening flags are always emitted and cannot be switched off by the spec.
``assert_safe_create_args`` then re-parses the finished argument list against an
*allowlist* of flags (anything the builder would not emit is rejected) and
checks the security-relevant values, so a future change to the builder cannot
silently weaken the container.
"""

from __future__ import annotations

import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

from pydantic import SecretStr

from gtaf_factory.sandbox.errors import policy_violation
from gtaf_factory.sandbox.models import AppliedLimits, SandboxSpec
from gtaf_factory.sandbox.mounts import (
    CACHE_TARGET_RE,
    CACHE_VOLUME_RE,
    DEPS_VOLUME_RE,
    MAX_DEPENDENCY_VOLUMES,
    MountPlan,
    assert_mount_source_allowed,
    mount_fields,
)
from gtaf_factory.sandbox.network import NetworkPlan
from gtaf_factory.sandbox.policies import (
    CONTAINER_LABEL,
    COPY_ID_LABEL,
    ENV_NAME_RE,
    SESSION_KIND_LABEL,
    SandboxPolicy,
    parse_size,
)

CONTAINER_NAME_PREFIX = "ai-factory-"
_EXTRA_LABEL_KEYS = frozenset({SESSION_KIND_LABEL, COPY_ID_LABEL})
_LABEL_VALUE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}")
LOG_MAX_SIZE = "10m"

#: Where an install check puts a Python project's dependencies (``pip install --user`` installs
#: under ``PYTHONUSERBASE``, and Python puts that folder's site-packages on its path by itself): the
#: root filesystem is read-only, so they live in the workspace, and every container imports them.
#: (``pip install --target`` stages the whole install in /tmp first, which is too small.)
PYTHON_DEPS_DIR = "/workspace/.pydeps"

BASE_ENV: dict[str, str] = {
    "HOME": "/home/sandbox",
    "TMPDIR": "/tmp",
    "LANG": "C.UTF-8",
    "CI": "true",
    "PYTHONUSERBASE": PYTHON_DEPS_DIR,
}

_VALUE_FLAGS = frozenset(
    {
        "--name",
        "--label",
        "--pull",
        "--cap-drop",
        "--security-opt",
        "--user",
        "--pids-limit",
        "--memory",
        "--memory-swap",
        "--cpus",
        "--ulimit",
        "--ipc",
        "--hostname",
        "--workdir",
        "--log-driver",
        "--log-opt",
        "--network",
        "--mount",
        "--tmpfs",
        "-e",
        "--env",
    }
)
_BOOL_FLAGS = frozenset({"--init", "--read-only", "--no-healthcheck"})
FORBIDDEN_FLAGS = frozenset(
    {
        "--privileged",
        "--cap-add",
        "--device",
        "--device-cgroup-rule",
        "--device-read-bps",
        "--device-write-bps",
        "--gpus",
        "--pid",
        "--uts",
        "--userns",
        "--cgroupns",
        "--cgroup-parent",
        "--volumes-from",
        "-v",
        "--volume",
        "--volume-driver",
        "--oom-kill-disable",
        "--oom-score-adj",
        "--group-add",
        "--runtime",
        "--sysctl",
        "--env-file",
        "--net",
        "--link",
        "--rm",
        "--entrypoint",
        "-p",
        "--publish",
        "-P",
        "--publish-all",
    }
)
_REQUIRED_PAIRS: tuple[tuple[str, str], ...] = (
    ("--pull", "never"),
    ("--cap-drop", "ALL"),
    ("--security-opt", "no-new-privileges"),
    ("--ipc", "private"),
    ("--label", f"{CONTAINER_LABEL}=true"),
)
_REQUIRED_FLAGS = frozenset(
    {
        "--init",
        "--read-only",
        "--no-healthcheck",
        "--name",
        "--user",
        "--pids-limit",
        "--memory",
        "--memory-swap",
        "--cpus",
        "--network",
    }
)


@dataclass(frozen=True)
class CreatePlan:
    args: list[str]
    container_name: str
    # Values for ``-e NAME`` entries; passed only through the create subprocess env.
    secret_values: dict[str, SecretStr]
    limits: AppliedLimits


def resolve_limits(
    spec: SandboxSpec,
    policy: SandboxPolicy,
    *,
    default_timeout: int | None = None,
    timeout_ceiling: int | None = None,
) -> AppliedLimits:
    """Apply the spec's limits; callers may never exceed the policy ceilings.

    ``timeout_ceiling`` replaces the coding agent's ceiling for a preview session only."""
    ceiling = timeout_ceiling or policy.effective_timeout_ceiling
    timeout = min(default_timeout or policy.timeout_seconds, ceiling)
    if spec.timeout_seconds is not None:
        if spec.timeout_seconds > ceiling:
            raise policy_violation(
                "timeout exceeds the policy maximum",
                requested=spec.timeout_seconds,
                maximum=ceiling,
            )
        timeout = spec.timeout_seconds

    memory, memory_bytes = policy.memory, policy.memory_bytes
    if spec.memory is not None:
        try:
            requested = parse_size(spec.memory)
        except ValueError:
            raise policy_violation("invalid memory value", requested=spec.memory) from None
        if requested > policy.memory_ceiling_bytes:
            raise policy_violation(
                "memory exceeds the policy maximum",
                requested=spec.memory,
                maximum=policy.memory_ceiling or policy.memory,
            )
        if requested < 6 * 1024**2:
            raise policy_violation("memory must be at least 6m (Docker minimum)")
        memory, memory_bytes = spec.memory, requested

    cpus = policy.cpus
    if spec.cpus is not None:
        if spec.cpus > policy.effective_cpus_ceiling:
            raise policy_violation(
                "cpus exceeds the policy maximum",
                requested=spec.cpus,
                maximum=policy.effective_cpus_ceiling,
            )
        cpus = spec.cpus

    pids = policy.pids_limit
    if spec.pids is not None:
        ceiling_pids = policy.pids_ceiling or policy.pids_limit
        if spec.pids > ceiling_pids:
            raise policy_violation(
                "pids exceeds the policy maximum", requested=spec.pids, maximum=ceiling_pids
            )
        pids = spec.pids

    return AppliedLimits(
        memory=memory,
        memory_bytes=memory_bytes,
        cpus=cpus,
        pids=pids,
        timeout_seconds=timeout,
        nofile=policy.nofile_limit,
        fsize_bytes=policy.fsize_limit_bytes,
        tmpfs_size=policy.tmpfs_size,
        max_workspace_bytes=policy.max_workspace_bytes,
    )


def container_name(spec: SandboxSpec) -> str:
    return f"{CONTAINER_NAME_PREFIX}{spec.workflow_id}-{spec.run_id}-{secrets.token_hex(4)}"


def build_create_args(
    *,
    spec: SandboxSpec,
    policy: SandboxPolicy,
    image: str,
    limits: AppliedLimits,
    mounts: MountPlan,
    network: NetworkPlan,
    env: dict[str, str],
    secret_env: dict[str, SecretStr],
    uid: int,
    gid: int,
    project_dir: Path,
    name: str | None = None,
    now: float | None = None,
    owner_pid: int | None = None,
    context: str = "validation",
    extra_labels: dict[str, str] | None = None,
) -> CreatePlan:
    name = name or container_name(spec)
    created = int(now if now is not None else time.time())
    pid = owner_pid if owner_pid is not None else os.getpid()
    memory = str(limits.memory_bytes)
    workdir = (
        policy.workspace_mount
        if spec.workdir is None
        else f"{policy.workspace_mount}/{spec.workdir}"
    )

    args: list[str] = [
        "create",
        "--name", name,
        "--label", f"{CONTAINER_LABEL}=true",
        "--label", f"ai-factory.workflow_id={spec.workflow_id}",
        "--label", f"ai-factory.run_id={spec.run_id}",
        "--label", f"ai-factory.created_at={created}",
        "--label", f"ai-factory.owner_pid={pid}",
    ]  # fmt: skip
    for key, value in (extra_labels or {}).items():
        if key not in _EXTRA_LABEL_KEYS or not _LABEL_VALUE_RE.fullmatch(value):
            raise policy_violation("label not allowed", label=key)
        args += ["--label", f"{key}={value}"]
    args += [
        "--pull", "never",
        "--init",
        "--read-only",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--user", f"{uid}:{gid}",
        "--pids-limit", str(limits.pids),
        "--memory", memory,
        "--memory-swap", memory,
        "--cpus", f"{limits.cpus:g}",
        "--ulimit", f"nofile={limits.nofile}:{limits.nofile}",
        "--ulimit", "core=0",
        "--ulimit", f"fsize={limits.fsize_bytes}:{limits.fsize_bytes}",
        "--ipc", "private",
        "--hostname", "sandbox",
        "--workdir", workdir,
        "--log-driver", "json-file",
        "--log-opt", f"max-size={LOG_MAX_SIZE}",
        "--log-opt", "max-file=1",
        "--no-healthcheck",
        "--network", network.docker_network,
    ]  # fmt: skip
    for mount in mounts.mount_args:
        args += ["--mount", mount]
    for tmpfs in mounts.tmpfs_args:
        args += ["--tmpfs", tmpfs]

    container_env = {**BASE_ENV, **network.env, **env}
    for key, value in container_env.items():
        args += ["-e", f"{key}={value}"]
    # Secrets: name only in argv; the value travels in the docker CLI's own env.
    for key in sorted(secret_env):
        args += ["-e", key]

    args.append(image)
    args.extend(spec.command)

    assert_safe_create_args(args, policy, project_dir, context=context)
    return CreatePlan(args=args, container_name=name, secret_values=dict(secret_env), limits=limits)


def _split_flag(token: str) -> tuple[str, str | None]:
    if token.startswith("--") and "=" in token:
        flag, value = token.split("=", 1)
        return flag, value
    return token, None


def walk_create_flags(args: list[str]) -> tuple[dict[str, list[str]], set[str], str | None]:
    """Parse the flags of a ``docker create`` argv up to the image: ``(values by flag, boolean
    flags present, image)``. A forbidden flag (``--publish`` among them) or one the builder never
    emits is a POLICY_VIOLATION, wherever in the flags it stands."""
    if not args or args[0] != "create":
        raise policy_violation("not a docker create command")
    seen: dict[str, list[str]] = {}
    present: set[str] = set()
    i = 1
    image: str | None = None
    while i < len(args):
        token = args[i]
        if not token.startswith("-"):
            image = token
            break
        flag, inline = _split_flag(token)
        if flag in FORBIDDEN_FLAGS:
            raise policy_violation(f"forbidden docker flag {flag}", flag=flag)
        if flag in _BOOL_FLAGS:
            if inline is not None and inline.lower() not in {"true", "1"}:
                raise policy_violation(f"{flag} may not be disabled", flag=flag)
            present.add(flag)
            i += 1
            continue
        if flag not in _VALUE_FLAGS:
            raise policy_violation(f"unsupported docker flag {flag}", flag=flag[:40])
        if inline is None:
            if i + 1 >= len(args):
                raise policy_violation(f"{flag} has no value", flag=flag)
            value = args[i + 1]
            i += 2
        else:
            value = inline
            i += 1
        seen.setdefault(flag, []).append(value)
        present.add(flag)
    return seen, present, image


def assert_safe_create_args(
    args: list[str], policy: SandboxPolicy, project_dir: Path, *, context: str = "validation"
) -> None:
    """Re-parse a ``docker create`` argv and reject anything unsafe."""
    seen, present, image = walk_create_flags(args)
    if image is None:
        raise policy_violation("docker create has no image")
    missing = sorted(_REQUIRED_FLAGS - present)
    if missing:
        raise policy_violation("required hardening flags are missing", missing=missing)
    for flag, value in _REQUIRED_PAIRS:
        if value not in seen.get(flag, []):
            raise policy_violation(f"required {flag} {value} is missing", flag=flag)

    for flag in (
        "--network",
        "--user",
        "--memory",
        "--memory-swap",
        "--ipc",
        "--pull",
        "--name",
        "--workdir",
    ):
        if len(seen.get(flag, [])) != 1:
            raise policy_violation(f"{flag} must appear exactly once", flag=flag)

    workdir = seen["--workdir"][0]
    mount_root = policy.workspace_mount
    if workdir != mount_root and not (
        workdir.startswith(f"{mount_root}/") and ".." not in workdir.split("/")
    ):
        raise policy_violation("--workdir must stay inside the workspace mount", workdir=workdir)

    network = seen["--network"][0]
    if network in {"host", "default"} or network.startswith("container"):
        raise policy_violation("host/container network namespaces are forbidden", network=network)
    if seen["--ipc"][0] != "private":
        raise policy_violation("--ipc must be private")
    if seen["--pull"][0] != "never":
        raise policy_violation("--pull must be never")
    for value in seen.get("--cap-drop", []):
        if value.upper() != "ALL":
            raise policy_violation("--cap-drop must be ALL", value=value)
    for value in seen.get("--security-opt", []):
        if value != "no-new-privileges":
            raise policy_violation("only --security-opt no-new-privileges is allowed", value=value)

    user = seen["--user"][0]
    uid, _, gid = user.partition(":")
    if uid in {"0", "root", ""} or gid in {"0", "root"} or not uid.isdigit():
        raise policy_violation("the container must run as a numeric non-root user", user=user)

    if seen["--memory"][0] != seen["--memory-swap"][0]:
        raise policy_violation("--memory-swap must equal --memory (no swap)")

    workspace_targets = 0
    cache_mounts = 0
    dependency_mounts = 0
    for mount in seen.get("--mount", []):
        fields = mount_fields(mount)
        if fields.get("type") == "volume" and DEPS_VOLUME_RE.fullmatch(fields.get("source", "")):
            # A workspace's dependency folder (sandbox.deps): only inside the workspace, nothing
            # else in the mount.
            dependency_mounts += 1
            dep_target = fields.get("target", "")
            parts = dep_target.removeprefix(f"{policy.workspace_mount}/").split("/")
            if (
                dependency_mounts > MAX_DEPENDENCY_VOLUMES
                or not dep_target.startswith(f"{policy.workspace_mount}/")
                or any(p in ("", ".", "..", ".git") for p in parts)
                or set(fields) - {"type", "source", "target"}
            ):
                raise policy_violation("unexpected dependency volume mount", mount=mount)
            continue
        if fields.get("type") == "volume":
            # The one volume that may exist: an image's package cache (a fixed name and target
            # shape, nothing else in the mount: no driver, no subpath, no nocopy trick).
            cache_mounts += 1
            if (
                cache_mounts > 1
                or not CACHE_VOLUME_RE.fullmatch(fields.get("source", ""))
                or not CACHE_TARGET_RE.fullmatch(fields.get("target", ""))
                or set(fields) - {"type", "source", "target", "readonly"}
            ):
                raise policy_violation("unexpected volume mount", mount=mount)
            continue
        if fields.get("type") != "bind":
            raise policy_violation("only bind mounts are allowed", mount=mount)
        if fields.get("bind-propagation") != "rprivate":
            raise policy_violation("bind mounts must use rprivate propagation", mount=mount)
        source = fields.get("source") or fields.get("src")
        target = fields.get("target") or fields.get("dst") or fields.get("destination")
        if not source or not target:
            raise policy_violation("mount needs a source and target", mount=mount)
        assert_mount_source_allowed(source, policy, project_dir, context)
        if target == policy.workspace_mount:
            workspace_targets += 1
        elif target != f"{policy.workspace_mount}/.git" or "readonly" not in fields:
            raise policy_violation("unexpected mount target", target=target)
    if workspace_targets != 1:
        raise policy_violation("exactly one workspace mount is required")

    for env_item in seen.get("-e", []) + seen.get("--env", []):
        name = env_item.split("=", 1)[0]
        if not ENV_NAME_RE.fullmatch(name) and name.lower() not in {
            "http_proxy",
            "https_proxy",
            "no_proxy",
        }:
            raise policy_violation("invalid environment variable name", name=name[:80])
