"""Workspace validation and mount construction.

Exactly one host directory is mounted (the workspace), optionally with its
``.git`` re-mounted read-only on top. Every mount source the builder emits is
also checked against a deny-list (defence in depth).
"""

from __future__ import annotations

import os
import re
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from gtaf_factory.sandbox.errors import policy_violation
from gtaf_factory.sandbox.policies import PREVIEW_SESSION, SandboxPolicy, parse_size

HOME_IN_CONTAINER = "/home/sandbox"
TMP_IN_CONTAINER = "/tmp"

# Characters that would break or inject into a ``--mount`` CSV value.
UNSAFE_MOUNT_CHARS = frozenset(',="\n\r\t\x00')

# Never mountable, nor may an ancestor of them be mounted.
DENIED_PATHS: tuple[str, ...] = (
    "/",
    "/etc",
    "/home",
    "/root",
    "/var",
    "/proc",
    "/sys",
    "/dev",
    "/run",
    "/boot",
    "/usr",
    "/var/run/docker.sock",
    "/run/docker.sock",
    "/var/lib/docker",
)
# Nothing inside these trees may be mounted either.
DENIED_SUBTREES: tuple[str, ...] = (
    "/etc",
    "/root",
    "/proc",
    "/sys",
    "/dev",
    "/run",
    "/var/run",
    "/boot",
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/var/lib/docker",
)
_WINDOWS_DENIED_SUBTREES: tuple[str, ...] = (
    "C:/Windows",
    "C:/Program Files",
    "C:/Program Files (x86)",
    "C:/ProgramData/Docker",
    "C:/ProgramData/DockerDesktop",
)


# The one volume a sandbox container may have besides bind mounts: an image's package cache.
# An image says so in the ``CACHE_LABEL`` label (``<name>:<path>:<VARIABLE>``, or several
# variables joined by ``+`` for tools that share the folder, such as pip and npm); the volume is
# ``ai-factory-cache-<name>``, mounted under ``/cache`` and pointed at by the variable(s).
CACHE_VOLUME_RE = re.compile(r"ai-factory-cache-[a-z0-9][a-z0-9-]*")
CACHE_TARGET_RE = re.compile(r"/cache/(?!.*\.\.)[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")
#: A workspace's dependency folder on a Docker volume (``gtaf_factory.sandbox.deps``): a fixed name shape, and
#: mounted only inside the workspace.
DEPS_VOLUME_RE = re.compile(r"ai-factory-deps-[0-9a-f]{16}-[a-z0-9][a-z0-9-]{0,47}")
MAX_DEPENDENCY_VOLUMES = 16
_CACHE_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
_CACHE_ENV_RE = re.compile(r"[A-Z][A-Z0-9_]*")


@dataclass(frozen=True)
class CacheSpec:
    """An image's package cache: the Docker volume, where it is mounted, and the variable that
    tells the tool to use it."""

    volume: str
    path: str
    env: str

    @property
    def envs(self) -> tuple[str, ...]:
        """Every variable the label names (``PIP_CACHE_DIR+NPM_CONFIG_CACHE``)."""
        return tuple(self.env.split("+"))


def parse_cache_label(value: str | None) -> CacheSpec | None:
    """The cache an image's label asks for; ``None`` for no label. A label that is present but
    malformed is refused (POLICY_VIOLATION), never ignored: nothing may ride along in it."""
    if value is None or not value.strip():
        return None
    parts = value.strip().split(":")
    if len(parts) != 3:
        raise policy_violation("malformed cache label (expected name:path:VARIABLE)", label=value)
    name, path, env = parts
    if (
        not _CACHE_NAME_RE.fullmatch(name)
        or not CACHE_TARGET_RE.fullmatch(path)
        or not all(_CACHE_ENV_RE.fullmatch(name) for name in env.split("+"))
        or len(env.split("+")) > 4
    ):
        raise policy_violation("malformed cache label", label=value)
    return CacheSpec(volume=f"ai-factory-cache-{name}", path=path, env=env)


@dataclass(frozen=True)
class MountPlan:
    workspace: Path
    mount_args: tuple[str, ...]  # values for ``--mount``
    tmpfs_args: tuple[str, ...]  # values for ``--tmpfs``
    git_protected: bool  # nested read-only .git mount applied


def is_link(path: Path) -> bool:
    """Symlink, or (on Windows) a directory junction, which ``is_symlink`` misses."""
    isjunction = getattr(os.path, "isjunction", None)
    return path.is_symlink() or bool(isjunction and isjunction(path))


def _resolve(path: Path | str) -> Path:
    return Path(path).resolve(strict=False)


def _inside_or_equal(child: Path, parent: Path) -> bool:
    return child == parent or parent in child.parents


def denied_paths(policy: SandboxPolicy, project_dir: Path) -> list[Path]:
    root = _resolve(policy.workspace_root)
    paths = [_resolve(p) for p in DENIED_PATHS]
    paths += [_resolve(project_dir), _resolve(Path.home()), root, root.parent]
    paths += [_resolve(p) for p in policy.extra_denied_mount_paths]
    return paths


def denied_subtrees(project_dir: Path) -> list[Path]:
    trees = [_resolve(p) for p in DENIED_SUBTREES] + [_resolve(project_dir)]
    if sys.platform == "win32":
        trees += [_resolve(p) for p in _WINDOWS_DENIED_SUBTREES]
    return trees


def in_local_copy(path: Path, policy: SandboxPolicy) -> bool:
    """``path`` is ``<local_copy_root>/<copy>/repo`` (resolved): the one place a preview session
    may mount from. False when sessions are off (no root)."""
    if policy.local_copy_root is None:
        return False
    root = _resolve(policy.local_copy_root)
    return path.name == "repo" and path.parent.parent == root and path.parent != root


def assert_mount_source_allowed(
    source: Path | str, policy: SandboxPolicy, project_dir: Path, context: str = "validation"
) -> None:
    """Reject deny-listed host paths, their ancestors, and anything under system trees.

    ``context="preview_session"`` is the single exemption: a local copy's ``repo`` folder lies
    inside the factory folder, which is otherwise never mountable. Every other denied path and
    tree still applies to it, and every other context is checked exactly as before."""
    raw = Path(source)
    resolved = _resolve(raw)
    if raw.name.startswith(".env") or resolved.name.startswith(".env"):
        raise policy_violation("refusing to mount a .env file", source=str(raw))
    try:
        if stat.S_ISSOCK(resolved.lstat().st_mode):
            raise policy_violation("refusing to mount a socket", source=str(raw))
    except OSError:
        pass
    for denied in denied_paths(policy, project_dir):
        if _inside_or_equal(denied, resolved):
            raise policy_violation(
                "mount source is (or contains) a denied host path",
                source=str(raw),
                denied=str(denied),
            )
    # The copy's ``repo`` folder, and the ``.git`` folder inside it that is re-mounted read-only.
    repo = resolved.parent if resolved.name == ".git" else resolved
    exempt = (
        _resolve(project_dir)
        if context == PREVIEW_SESSION and in_local_copy(repo, policy)
        else None
    )
    for tree in denied_subtrees(project_dir):
        if tree == exempt:
            continue
        if _inside_or_equal(resolved, tree):
            raise policy_violation(
                "mount source is inside a denied host tree", source=str(raw), tree=str(tree)
            )


def _validate_local_copy_repo(path: Path, policy: SandboxPolicy) -> Path:
    """The ``preview_session`` workspace: ``<local_copy_root>/<copy>/repo``, a real folder of a
    real copy folder, with no link anywhere between the root and it."""
    if policy.local_copy_root is None:
        raise policy_violation("preview sessions are not enabled (no local copy root)")
    root = _resolve(policy.local_copy_root)
    resolved = _resolve(path)
    if not in_local_copy(resolved, policy):
        raise policy_violation(
            "a preview session may only mount <local copy root>/<copy>/repo",
            path=str(resolved),
            root=str(root),
        )
    copy = Path(path).parent
    for part in (Path(path), copy):
        if is_link(part):
            raise policy_violation("a local copy folder must not be a symlink", path=str(part))
    if not (copy / ".private").is_dir():
        raise policy_violation("not a local copy folder (no .private)", path=str(copy))
    return resolved


def validate_workspace(
    path: Path, policy: SandboxPolicy, project_dir: Path, context: str = "validation"
) -> Path:
    """Return the resolved workspace path or raise POLICY_VIOLATION."""
    if ".." in Path(path).parts:
        raise policy_violation("workspace path must not contain '..'", path=str(path))
    if is_link(Path(path)):
        raise policy_violation("workspace path must not be a symlink", path=str(path))
    if not Path(path).exists():
        raise policy_violation("workspace path does not exist", path=str(path))
    if not Path(path).is_dir():
        raise policy_violation("workspace path is not a directory", path=str(path))
    if context == PREVIEW_SESSION:
        resolved = _validate_local_copy_repo(Path(path), policy)
        if any(ch in UNSAFE_MOUNT_CHARS for ch in str(resolved)):
            raise policy_violation(
                "workspace path contains characters unsafe in a mount argument", path=str(resolved)
            )
        assert_mount_source_allowed(resolved, policy, project_dir, context)
        return resolved
    resolved = _resolve(path)
    root = _resolve(policy.workspace_root)
    if resolved == root or root not in resolved.parents:
        raise policy_violation(
            "workspace must be strictly inside FACTORY_WORKSPACE_ROOT",
            path=str(resolved),
            root=str(root),
        )
    if any(ch in UNSAFE_MOUNT_CHARS for ch in str(resolved)):
        raise policy_violation(
            "workspace path contains characters unsafe in a mount argument", path=str(resolved)
        )
    assert_mount_source_allowed(resolved, policy, project_dir)
    return resolved


def validate_workdir(workspace: Path, workdir: str | None) -> None:
    """A ``workdir`` must be a real directory inside the workspace (no links on the way).

    The container would otherwise create a missing directory itself, owned by root.
    """
    if workdir is None:
        return
    current = workspace
    for segment in workdir.split("/"):
        current = current / segment
        if is_link(current):
            raise policy_violation("workdir must not pass through a symlink", workdir=workdir)
    if not current.is_dir():
        raise policy_violation("workdir does not exist in the workspace", workdir=workdir)


def build_mounts(
    workspace: Path,
    policy: SandboxPolicy,
    *,
    git_read_only: bool,
    uid: int,
    gid: int,
    project_dir: Path,
    context: str = "validation",
    cache: CacheSpec | None = None,
    cache_writable: bool = False,
    dependencies: Sequence[tuple[str, str]] = (),
) -> MountPlan:
    target = policy.workspace_mount
    mounts = [f"type=bind,source={workspace},target={target},bind-propagation=rprivate"]
    git_dir = workspace / ".git"
    git_protected = False
    if git_read_only:
        if is_link(git_dir):
            raise policy_violation("workspace .git is a symlink", path=str(git_dir))
        if git_dir.is_dir():
            mounts.append(
                f"type=bind,source={git_dir},target={target}/.git,readonly,"
                "bind-propagation=rprivate"
            )
            git_protected = True
    for spec in mounts:
        source = mount_source(spec)
        if source is None or any(ch in UNSAFE_MOUNT_CHARS - {",", "="} for ch in source):
            raise policy_violation("invalid mount source", mount=spec)
        assert_mount_source_allowed(source, policy, project_dir, context)
    if cache is not None:
        # A named volume has no host path to check; its shape is fixed by ``CacheSpec`` and
        # re-checked by ``assert_safe_create_args``. Read-only unless this is an install step.
        mounts.append(
            f"type=volume,source={cache.volume},target={cache.path}"
            + ("" if cache_writable else ",readonly")
        )
    for volume, relative in dependencies[:MAX_DEPENDENCY_VOLUMES]:
        # ``gtaf_factory.sandbox.deps``: the workspace's dependency folders (node_modules ...) on Docker
        # volumes, over their place in the workspace. Writable: they belong to this workspace.
        if not DEPS_VOLUME_RE.fullmatch(volume) or ".." in relative.split("/"):
            raise policy_violation("invalid dependency volume", volume=volume)
        mounts.append(f"type=volume,source={volume},target={target}/{relative}")

    size = parse_size(policy.tmpfs_size)
    tmp_opts = ["rw", "nosuid", "nodev"] + (["noexec"] if policy.tmpfs_noexec else [])
    tmpfs = (
        f"{TMP_IN_CONTAINER}:{','.join(tmp_opts)},size={size},mode=1777,uid={uid},gid={gid}",
        f"{HOME_IN_CONTAINER}:rw,nosuid,nodev,size={size},mode=0700,uid={uid},gid={gid}",
    )
    return MountPlan(
        workspace=workspace,
        mount_args=tuple(mounts),
        tmpfs_args=tmpfs,
        git_protected=git_protected,
    )


def mount_source(spec: str) -> str | None:
    """Extract ``source=`` from a ``--mount`` value (our values never quote)."""
    for part in spec.split(","):
        key, sep, value = part.partition("=")
        if sep and key in {"source", "src"}:
            return value
    return None


def mount_fields(spec: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for part in spec.split(","):
        key, sep, value = part.partition("=")
        fields[key] = value if sep else "true"
    return fields
