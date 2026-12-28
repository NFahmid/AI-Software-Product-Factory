"""Open the install proxy to the package registries a repository's install checks need.

An install check (``npm ci``, ``pip install``) is the only step with a network, and it reaches the
internet only through the install proxy (``ai-factory-preview-proxy``), which allows the hosts on
its list and nothing else. The list used to be an environment variable a person edited by hand
(``PREVIEW_EGRESS_ALLOWLIST``) followed by a restart; a repository whose registry was missing
failed at its install with a network error.

Here the factory does it: the hosts come from the toolchain files of the stack registry
(``registries:``; validated host names, reviewed with the toolchain, never from the repository),
are added to what the proxy already allows (nothing is ever removed), and the one proxy container
is recreated by ``docker compose`` with the longer list, in the compose project it was started in.
The proxy itself is unchanged: deny by default, CONNECT to port 443 only.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field

from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.stacks import get_registry
from gtaf_factory.stacks.registry import SANDBOX_DIR, first_word
from gtaf_factory.stacks.spec import ToolchainSpec

logger = get_logger(__name__)

PROXY_CONTAINER = "ai-factory-preview-proxy"
PROXY_SERVICE = "ai-factory-preview-proxy"
ALLOWLIST_VARIABLE = "PREVIEW_EGRESS_ALLOWLIST"
MIRRORS_VARIABLE = "PREVIEW_EGRESS_MIRRORS"
COMPOSE_FILE = SANDBOX_DIR / "proxy" / "docker-compose.sandbox-proxy.yml"
_HOST_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_TIMEOUT_SECONDS = 180

Run = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True, slots=True)
class ProxyUpdate:
    """What ``ensure_registries`` found and did."""

    needed: tuple[str, ...]
    #: Hosts that were missing and are now allowed.
    added: tuple[str, ...] = ()
    ok: bool = True
    #: Why it could not be done (the proxy is not running, docker is missing, compose failed).
    problem: str | None = None
    allowed: tuple[str, ...] = field(default_factory=tuple)

    @property
    def changed(self) -> bool:
        return bool(self.added) and self.ok


def registries_for_commands(commands: Iterable[str]) -> set[str]:
    """The registries of the toolchains whose install commands ``commands`` are: a command whose
    first word is one of a toolchain's tools, or the first word of one of its own install commands
    (``pip`` for Python, whose tools are ``python`` and ``pytest``)."""
    registry = get_registry()
    launchers = registry.launchers()
    hosts: set[str] = set()
    for command in commands:
        tool = first_word(command, launchers)
        for spec in registry.toolchains.values():
            if tool in spec.tools or tool in _install_words(spec):
                hosts.update(spec.registries)
    return hosts


def _install_words(spec: ToolchainSpec) -> set[str]:
    install = spec.install
    if install is None:
        return set()
    commands = [install.command, install.command_without_lockfile or ""]
    commands += [v.command for v in install.by_file]
    return {c.split()[0] for c in commands if c.strip() and not c.startswith("{")}


def _inspect(docker: str, run: Run) -> dict | None:  # type: ignore[type-arg]
    result = run(
        [docker, "inspect", PROXY_CONTAINER],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    return data[0] if isinstance(data, list) and data else None


def _env_value(info: dict, name: str) -> str | None:  # type: ignore[type-arg]
    for item in (info.get("Config") or {}).get("Env") or []:
        key, _, value = str(item).partition("=")
        if key == name:
            return value
    return None


def _allowed(info: dict) -> set[str]:  # type: ignore[type-arg]
    value = _env_value(info, "EGRESS_ALLOWLIST") or ""
    return {h.strip().lower() for h in value.split(",") if h.strip()}


def ensure_registries(
    hosts: Collection[str],
    *,
    docker: str | None = None,
    run: Run = subprocess.run,
    on_line: Callable[[str], None] | None = None,
) -> ProxyUpdate:
    """Make the install proxy allow ``hosts`` (plus everything it allowed already)."""
    needed = tuple(sorted({h.strip().lower() for h in hosts if h.strip()}))
    bad = [h for h in needed if not _HOST_RE.fullmatch(h)]
    if bad:
        return ProxyUpdate(needed, ok=False, problem=f"not a host name: {', '.join(bad)}")
    if not needed:
        return ProxyUpdate(needed)
    docker = docker or shutil.which("docker")
    if docker is None:
        return ProxyUpdate(needed, ok=False, problem="the docker command was not found")
    info = _inspect(docker, run)
    if info is None:
        return ProxyUpdate(
            needed,
            ok=False,
            problem=(
                f"the install proxy ({PROXY_CONTAINER}) is not running; start it with "
                f"docker compose -f {COMPOSE_FILE.as_posix()} up -d"
            ),
        )
    current = _allowed(info)
    missing = tuple(h for h in needed if h not in current)
    if not missing:
        return ProxyUpdate(needed, allowed=tuple(sorted(current)))
    allowed = sorted(current | set(needed))
    labels = (info.get("Config") or {}).get("Labels") or {}
    project = labels.get("com.docker.compose.project")
    files = labels.get("com.docker.compose.project.config_files") or str(COMPOSE_FILE)
    command = [docker, "compose"]
    if project:
        command += ["-p", project]
    for name in str(files).split(","):
        command += ["-f", name]
    command += ["up", "-d", "--no-deps", PROXY_SERVICE]
    env = {**os.environ, ALLOWLIST_VARIABLE: ",".join(allowed)}
    mirrors = _env_value(info, "EGRESS_MIRRORS")
    if mirrors is not None:  # the registry mirrors it had stay as they were
        env[MIRRORS_VARIABLE] = mirrors
    if on_line is not None:
        on_line(f"recreating {PROXY_CONTAINER} to also allow {', '.join(missing)}")
    try:
        result = run(
            command, capture_output=True, text=True, timeout=_TIMEOUT_SECONDS, env=env, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ProxyUpdate(needed, ok=False, problem=f"docker compose failed: {exc}")
    if result.returncode != 0:
        tail = " | ".join((result.stderr or result.stdout or "").strip().splitlines()[-3:])
        return ProxyUpdate(
            needed, ok=False, problem=f"docker compose exited {result.returncode}: {tail[:400]}"
        )
    after = _inspect(docker, run)
    now = _allowed(after) if after is not None else set()
    still = [h for h in needed if h not in now]
    if still:
        return ProxyUpdate(
            needed,
            ok=False,
            problem=f"the proxy was recreated but still does not allow {', '.join(still)}",
        )
    logger.info("install proxy now allows %s (added %s)", ",".join(allowed), ",".join(missing))
    return ProxyUpdate(needed, added=missing, allowed=tuple(sorted(now)))


def ensure_for_install_commands(
    commands: Iterable[str],
    *,
    docker: str | None = None,
    run: Run = subprocess.run,
    on_line: Callable[[str], None] | None = None,
) -> ProxyUpdate:
    """``ensure_registries`` for the registries the given install commands fetch from."""
    return ensure_registries(
        registries_for_commands(commands), docker=docker, run=run, on_line=on_line
    )


__all__ = [
    "ALLOWLIST_VARIABLE",
    "COMPOSE_FILE",
    "PROXY_CONTAINER",
    "ProxyUpdate",
    "ensure_for_install_commands",
    "ensure_registries",
    "registries_for_commands",
]
