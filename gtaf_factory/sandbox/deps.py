"""Dependency folders on Docker volumes, one set per workspace.

An install step fills ``node_modules`` (or ``.pydeps``) with tens of thousands of small files.
Written into the repository's host folder through Docker Desktop's file sharing (Windows, macOS)
that takes many times longer than into Docker's own disk: a Next.js ``npm ci`` measured over 30
minutes against 79 seconds. So those folders live on named Docker volumes mounted over their place
in the workspace, the same ones for every container of that workspace (the install, the checks, the
baseline, the coding agent), and removed once the workspace is gone.

Which folders: the stack registry's toolchains say (``dependency_dirs``: ``node_modules`` next to
each ``package.json``; ``/.pydeps`` at the root of a Python project). Nothing of the repository's
own code is ever on a volume, and the volume names are fixed by the factory:
``ai-factory-deps-<workspace hash>-<folder slug>``, mounted only under the workspace.

A new volume is made writable for the sandbox user the same way as the package cache: it is first
mounted over a folder of the image that the sandbox user owns (the image's cache folder), which
Docker copies the ownership from, then opened to every uid (``chmod 1777``). This runs on the
trusted side as an unprivileged, offline, read-only container. If anything of it fails, the
container simply runs without dependency volumes (the folders are written to the workspace as
before), never with a half-prepared one.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.sandbox.mounts import DEPS_VOLUME_RE, MAX_DEPENDENCY_VOLUMES, parse_cache_label
from gtaf_factory.sandbox.policies import CACHE_LABEL

logger = get_logger(__name__)

DEPS_VOLUME_PREFIX = "ai-factory-deps-"
DEPS_LABEL = "ai-factory.deps"
WORKSPACE_LABEL = "ai-factory.deps.workspace"
#: At most this many dependency volumes per workspace (a monorepo with many packages).
MAX_VOLUMES = MAX_DEPENDENCY_VOLUMES
#: How deep project folders are looked for (the same depth as the stack detection).
MAX_DEPTH = 4
_SEGMENT_RE = re.compile(r"\.?[A-Za-z0-9_][A-Za-z0-9._-]*")
_SKIP = frozenset(
    {
        ".git",
        "node_modules",
        ".pydeps",
        "vendor",
        "dist",
        "build",
        "target",
        ".venv",
        "venv",
        "__pycache__",
        ".next",
        ".dart_tool",
        ".pub-cache",
    }
)
SANDBOX_UID = 10001
PRUNE_INTERVAL_SECONDS = 600

Run = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True, slots=True)
class DependencyMount:
    volume: str
    #: The folder relative to the workspace (``frontend/node_modules``).
    relative: str

    def target(self, workspace_mount: str) -> str:
        return f"{workspace_mount}/{self.relative}"


def workspace_key(workspace: Path) -> str:
    return hashlib.sha256(str(workspace.resolve()).encode("utf-8")).hexdigest()[:16]


def _slug(relative: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", relative.lower()).strip("-")
    if len(slug) > 48:
        slug = slug[:39] + "-" + hashlib.sha256(relative.encode()).hexdigest()[:8]
    return slug or "root"


def _project_folders(workspace: Path) -> list[str]:
    """Folders of the workspace (``.`` first), skipping dependency, build and hidden folders."""
    found = ["."]
    stack: list[tuple[Path, str, int]] = [(workspace, ".", 0)]
    while stack:
        path, relative, depth = stack.pop()
        if depth >= MAX_DEPTH:
            continue
        try:
            entries = sorted(os.scandir(path), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith(".") or entry.name in _SKIP:
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            rel = entry.name if relative == "." else f"{relative}/{entry.name}"
            found.append(rel)
            stack.append((Path(entry.path), rel, depth + 1))
    return found


def dependency_mounts(workspace: Path, dirs: list[Any]) -> list[DependencyMount]:
    """The dependency folders of ``workspace`` for the toolchains' ``dependency_dirs``."""
    if not dirs:
        return []
    key = workspace_key(workspace)
    folders = _project_folders(workspace)
    wanted: list[str] = []
    for spec in dirs:
        has = [f for f in folders if any((workspace / f / m).is_file() for m in spec.markers)]
        if not has:
            continue
        if spec.name.startswith("/"):
            wanted.append(spec.name[1:])
        else:
            wanted += [spec.name if f == "." else f"{f}/{spec.name}" for f in has]
    mounts: list[DependencyMount] = []
    for relative in dict.fromkeys(wanted):
        if not all(_SEGMENT_RE.fullmatch(part) for part in relative.split("/")):
            continue
        mounts.append(DependencyMount(f"{DEPS_VOLUME_PREFIX}{key}-{_slug(relative)}", relative))
        if len(mounts) >= MAX_VOLUMES:
            break
    return mounts


def prime_command(
    image: str, volume: str, path: str, workspace_hex: str, docker: str = "docker"
) -> list[str]:
    """Create ``volume`` owned by the sandbox user and open it to every uid (see the module)."""
    return [
        docker,
        "run",
        "--rm",
        "--pull=never",
        "--network",
        "none",
        "--user",
        f"{SANDBOX_UID}:{SANDBOX_UID}",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--read-only",
        "--mount",
        f"type=volume,source={volume},target={path},"
        f"volume-label={DEPS_LABEL}=true,volume-label={WORKSPACE_LABEL}={workspace_hex}",
        "--entrypoint",
        "chmod",
        image,
        "1777",
        path,
    ]


class DependencyVolumes:
    """Prepares and removes the dependency volumes (host-side ``docker`` commands)."""

    def __init__(self, docker: str = "docker", run: Run = subprocess.run) -> None:
        self._docker = docker
        self._run = run
        self._ready: set[str] = set()
        self._lock = threading.Lock()
        self._pruned_at = 0.0

    def _call(self, argv: list[str], timeout: float = 120) -> subprocess.CompletedProcess[str]:
        return self._run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def ensure(
        self,
        workspace: Path,
        mounts: list[DependencyMount],
        image: str,
        image_labels: dict[str, str],
    ) -> bool:
        """Every volume of ``mounts`` exists and is writable. False: do not use them this time."""
        try:
            cache = parse_cache_label(image_labels.get(CACHE_LABEL))
        except Exception:  # noqa: BLE001 - the runner reports a malformed label itself
            return False
        if cache is None:
            return False  # no folder of the image the sandbox user owns: cannot prime
        workspace_hex = str(workspace.resolve()).encode("utf-8").hex()
        with self._lock:
            missing = [m for m in mounts if m.volume not in self._ready]
            if not missing:
                return True
            self._prune_now()
            for mount in missing:
                try:
                    exists = self._call([self._docker, "volume", "inspect", mount.volume], 60)
                    if exists.returncode != 0:
                        done = self._call(
                            prime_command(
                                image, mount.volume, cache.path, workspace_hex, self._docker
                            )
                        )
                        if done.returncode != 0:
                            logger.warning(
                                "dependency volume %s could not be prepared: %s",
                                mount.volume,
                                (done.stderr or done.stdout or "").strip()[-300:],
                            )
                            return False
                except (OSError, subprocess.SubprocessError) as exc:
                    logger.warning("dependency volume %s: %s", mount.volume, exc)
                    return False
                self._ready.add(mount.volume)
        return True

    def _prune_now(self) -> None:
        """Remove the dependency volumes of workspaces that no longer exist (at most every few
        minutes; the caller holds the lock)."""
        now = time.monotonic()
        if self._pruned_at and now - self._pruned_at < PRUNE_INTERVAL_SECONDS:
            return
        self._pruned_at = now
        prune_orphans(self._docker, self._run)


def prune_orphans(docker: str = "docker", run: Run = subprocess.run) -> list[str]:
    """Remove dependency volumes whose workspace folder is gone. Volumes in use are left alone."""
    try:
        listed = run(
            [
                docker,
                "volume",
                "ls",
                "--filter",
                f"label={DEPS_LABEL}=true",
                "--format",
                '{{.Name}} {{.Label "' + WORKSPACE_LABEL + '"}}',
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    removed: list[str] = []
    for line in (listed.stdout or "").splitlines():
        name, _, hexed = line.strip().partition(" ")
        if not DEPS_VOLUME_RE.fullmatch(name):
            continue
        try:
            path = bytes.fromhex(hexed.strip()).decode("utf-8")
        except ValueError:
            continue
        if not path or Path(path).exists():
            continue
        try:
            done = run(
                [docker, "volume", "rm", name],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0:
            removed.append(name)
    if removed:
        logger.info("removed %d dependency volume(s) of deleted workspaces", len(removed))
    return removed


__all__ = [
    "DEPS_VOLUME_RE",
    "DependencyMount",
    "DependencyVolumes",
    "dependency_mounts",
    "prime_command",
    "prune_orphans",
    "workspace_key",
]
