"""``docker create`` arguments for the preview gateway, and the check that they are safe.

A preview session runs the project's dev server in an app container that sits on an internal
network with no route out. To let the person open it in a browser, a second, fixed container (the
gateway: the factory's own image, no mounts, read-only, no capabilities) joins that internal
network and one ordinary network, publishes exactly one port bound to ``127.0.0.1``, and forwards
TCP to the app container's port and nothing else. The untrusted container never publishes a port.

``--publish`` is forbidden for every other container (``command_builder.FORBIDDEN_FLAGS``); this
module is the only place that emits it, and ``DockerCli.create_gateway`` the only caller that may
send it. Like ``assert_safe_create_args`` it re-parses the finished argument list against an
allow-list, so a later change to the builder cannot widen the container.
"""

from __future__ import annotations

import os
import re
import secrets
import time

from gtaf_factory.sandbox.command_builder import (
    CONTAINER_NAME_PREFIX,
    FORBIDDEN_FLAGS,
    LOG_MAX_SIZE,
)
from gtaf_factory.sandbox.errors import policy_violation
from gtaf_factory.sandbox.policies import (
    CONTAINER_LABEL,
    COPY_ID_LABEL,
    GATEWAY_IMAGE_PREFIX,
    GATEWAY_PORT,
    KIND_GATEWAY,
    SESSION_KIND_LABEL,
    SandboxPolicy,
)

PUBLISH = f"127.0.0.1:0:{GATEWAY_PORT}"
GATEWAY_UID = 10002
_NETWORK_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}")
_HOST_RE = re.compile(r"ai-factory-[a-z0-9][a-z0-9_.\-]{0,200}")
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}")
_BAD_NETWORKS = frozenset({"host", "bridge", "none", "default"})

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
        "--log-driver",
        "--log-opt",
        "--network",
        "--tmpfs",
        "--publish",
        "-e",
    }
)
_BOOL_FLAGS = frozenset({"--init", "--read-only", "--no-healthcheck"})
# Everything forbidden for a sandbox container stays forbidden here, except the one publish.
_FORBIDDEN = (FORBIDDEN_FLAGS - {"--publish"}) | {"--mount", "--workdir"}
_REQUIRED_PAIRS = (
    ("--pull", "never"),
    ("--cap-drop", "ALL"),
    ("--security-opt", "no-new-privileges"),
    ("--ipc", "private"),
    ("--label", f"{CONTAINER_LABEL}=true"),
    ("--label", f"{SESSION_KIND_LABEL}={KIND_GATEWAY}"),
)


def gateway_name(workflow_id: str, run_id: str) -> str:
    return f"{CONTAINER_NAME_PREFIX}{workflow_id}-{run_id}-gw-{secrets.token_hex(4)}"


def build_gateway_args(
    *,
    policy: SandboxPolicy,
    image: str,
    name: str,
    workflow_id: str,
    run_id: str,
    copy_id: str,
    target_host: str,
    target_port: int,
    networks: list[str],
    now: float | None = None,
    owner_pid: int | None = None,
) -> list[str]:
    """The ``docker create`` argv of a gateway forwarding to ``target_host:target_port``.

    ``networks``: the ordinary (egress) network first, so the published port has a route to the
    host, then the internal network the app container is on."""
    created = int(now if now is not None else time.time())
    pid = owner_pid if owner_pid is not None else os.getpid()
    args: list[str] = [
        "create",
        "--name", name,
        "--label", f"{CONTAINER_LABEL}=true",
        "--label", f"{SESSION_KIND_LABEL}={KIND_GATEWAY}",
        "--label", f"{COPY_ID_LABEL}={copy_id}",
        "--label", f"ai-factory.workflow_id={workflow_id}",
        "--label", f"ai-factory.run_id={run_id}",
        "--label", f"ai-factory.created_at={created}",
        "--label", f"ai-factory.owner_pid={pid}",
        "--pull", "never",
        "--init",
        "--read-only",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--user", f"{GATEWAY_UID}:{GATEWAY_UID}",
        "--pids-limit", "64",
        "--memory", "67108864",
        "--memory-swap", "67108864",
        "--cpus", "0.5",
        "--ulimit", "nofile=1024:1024",
        "--ulimit", "core=0",
        "--ipc", "private",
        "--hostname", "gateway",
        "--log-driver", "json-file",
        "--log-opt", f"max-size={LOG_MAX_SIZE}",
        "--log-opt", "max-file=1",
        "--no-healthcheck",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=1m",
    ]  # fmt: skip
    for network in networks:
        args += ["--network", network]
    args += [
        "--publish", PUBLISH,
        "-e", f"TARGET_HOST={target_host}",
        "-e", f"TARGET_PORT={target_port}",
        image,
    ]  # fmt: skip
    assert_safe_gateway_args(args)
    return args


def _split(token: str) -> tuple[str, str | None]:
    if token.startswith("--") and "=" in token:
        flag, value = token.split("=", 1)
        return flag, value
    return token, None


def assert_safe_gateway_args(args: list[str]) -> None:
    """Re-parse a gateway ``docker create`` argv and reject anything unsafe."""
    if not args or args[0] != "create":
        raise policy_violation("not a docker create command")
    seen: dict[str, list[str]] = {}
    present: set[str] = set()
    image: str | None = None
    i = 1
    while i < len(args):
        token = args[i]
        if not token.startswith("-"):
            image = token
            break
        flag, inline = _split(token)
        if flag in _FORBIDDEN:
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

    if image is None or i != len(args) - 1:
        raise policy_violation("a gateway create is the flags and the image, nothing after it")
    if not image.startswith(GATEWAY_IMAGE_PREFIX):
        raise policy_violation("not the gateway image", image=image[:80])
    required = {"--init", "--read-only", "--no-healthcheck", "--name", "--user", "--network"}
    required |= {"--pids-limit", "--memory", "--memory-swap", "--cpus", "--publish"}
    missing = sorted(required - present)
    if missing:
        raise policy_violation("required hardening flags are missing", missing=missing)
    for flag, value in _REQUIRED_PAIRS:
        if value not in seen.get(flag, []):
            raise policy_violation(f"required {flag} {value} is missing", flag=flag)
    for flag in ("--user", "--memory", "--memory-swap", "--ipc", "--pull", "--name"):
        if len(seen.get(flag, [])) != 1:
            raise policy_violation(f"{flag} must appear exactly once", flag=flag)
    if seen["--publish"] != [PUBLISH]:
        raise policy_violation("the gateway publishes exactly one loopback port", flag="--publish")
    if seen["--memory"][0] != seen["--memory-swap"][0]:
        raise policy_violation("--memory-swap must equal --memory (no swap)")
    if seen["--user"][0] != f"{GATEWAY_UID}:{GATEWAY_UID}":
        raise policy_violation("the gateway runs as its own non-root user")
    if any(v.upper() != "ALL" for v in seen["--cap-drop"]):
        raise policy_violation("--cap-drop must be ALL")
    if any(v != "no-new-privileges" for v in seen["--security-opt"]):
        raise policy_violation("only --security-opt no-new-privileges is allowed")
    networks = seen["--network"]
    if not 1 <= len(networks) <= 3:
        raise policy_violation("a gateway joins one to three networks", count=len(networks))
    for network in networks:
        if not _NETWORK_RE.fullmatch(network) or network in _BAD_NETWORKS:
            raise policy_violation("invalid gateway network", network=network[:80])
    env: dict[str, str] = {}
    for item in seen.get("-e", []):
        key, sep, value = item.partition("=")
        if not sep or key in env or key not in {"TARGET_HOST", "TARGET_PORT"}:
            raise policy_violation("the gateway takes only TARGET_HOST/TARGET_PORT", name=key[:40])
        env[key] = value
    if set(env) != {"TARGET_HOST", "TARGET_PORT"}:
        raise policy_violation("the gateway needs TARGET_HOST and TARGET_PORT")
    if not _HOST_RE.fullmatch(env["TARGET_HOST"]):
        raise policy_violation("the gateway may only forward to a factory container")
    if not env["TARGET_PORT"].isdigit() or not 1 <= int(env["TARGET_PORT"]) <= 65535:
        raise policy_violation("invalid gateway target port")
    for tmpfs in seen.get("--tmpfs", []):
        if not tmpfs.startswith("/tmp:") or "noexec" not in tmpfs:
            raise policy_violation("the gateway has only a small noexec /tmp", tmpfs=tmpfs[:80])
    for label in seen.get("--label", []):
        key, _, value = label.partition("=")
        if not key.startswith("ai-factory.") or not _ID_RE.fullmatch(value):
            raise policy_violation("invalid label", label=key[:60])


__all__ = ["PUBLISH", "assert_safe_gateway_args", "build_gateway_args", "gateway_name"]
