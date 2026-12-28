"""Where local copies live, and the checks that say whether that place is safe to use.

The root is a folder inside the factory folder. That is convenient (the person finds it) and needs
guarding: it must be ignored by the factory's own git repository, it must not overlap the workspace
root the sandbox mounts from, and it must not be (or contain) the policy directory. When any check
fails the feature stays off and the reason is shown once; the factory itself still starts.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from gtaf_factory.factory_common.home import factory_home
from gtaf_factory.factory_common.paths import DEFAULT_LOCAL_COPY_ROOT

_GIT_CHECK_TIMEOUT_SECONDS = 10


def factory_dir() -> Path:
    """The factory home: the source checkout, or ``$GTAF_FACTORY_HOME`` / the per-user data folder."""
    return factory_home()


def resolve_local_copy_root(setting: str | None, base: Path | None = None) -> Path:
    """The configured root as an absolute path; a relative setting is relative to the factory
    folder, never to the current directory."""
    raw = (setting or "").strip() or DEFAULT_LOCAL_COPY_ROOT
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (base or factory_dir()) / path
    return path


def _inside(path: Path, other: Path) -> bool:
    """``path`` is ``other`` or lies inside it (both resolved)."""
    return path == other or other in path.parents


def _resolve(path: Path) -> Path:
    return path.resolve(strict=False)


def _has_symlink_component(path: Path) -> bool:
    """Any existing part of ``path`` that is a symlink (or a Windows junction)."""
    current = path
    while True:
        try:
            if current.is_symlink() or (hasattr(current, "is_junction") and current.is_junction()):
                return True
        except OSError:
            return True
        if current.parent == current:
            return False
        current = current.parent


def _git_ignores(repo: Path, probe: Path) -> bool | None:
    """True/False: git says ``probe`` is / is not ignored. None: git could not tell."""
    try:
        done = subprocess.run(  # noqa: S603 - fixed argument list, no shell
            ["git", "-C", str(repo), "check-ignore", "-q", "--", str(probe)],  # noqa: S607
            capture_output=True,
            timeout=_GIT_CHECK_TIMEOUT_SECONDS,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode == 0:
        return True
    if done.returncode == 1:
        return False
    return None


def check_local_copy_root(
    root: Path,
    workspace_root: Path | str,
    policy_dir: Path | str,
    *,
    factory: Path | None = None,
) -> str | None:
    """Why local copies must stay off for this root, or ``None`` when the root is fine.

    The root is refused when it:

    * is the factory folder itself, or contains it;
    * overlaps ``FACTORY_WORKSPACE_ROOT`` (the sandbox's mount source);
    * contains, or lies inside, the policy directory;
    * is, or lies inside, a symlink;
    * lies inside the factory's git repository and git does not ignore it.
    """
    factory = _resolve(factory or factory_dir())
    resolved = _resolve(root)
    if _has_symlink_component(root):
        return f"the local copy root {root} is, or is inside, a symbolic link"
    if resolved == factory:
        return "the local copy root is the factory folder itself"
    if resolved in factory.parents:
        return "the local copy root contains the factory folder"
    workspaces = _resolve(Path(workspace_root))
    if _inside(resolved, workspaces) or _inside(workspaces, resolved):
        return "the local copy root overlaps FACTORY_WORKSPACE_ROOT"
    policies = _resolve(Path(policy_dir))
    if _inside(resolved, policies) or _inside(policies, resolved):
        return "the local copy root overlaps the policy directory"
    if _inside(resolved, factory) and (factory / ".git").exists():
        ignored = _git_ignores(factory, resolved / ".probe")
        if ignored is None:
            return "git could not tell whether the local copy root is ignored"
        if not ignored:
            return (
                f"the local copy root {resolved.relative_to(factory)} is inside the factory "
                "repository and not in .gitignore"
            )
    return None


__all__ = ["check_local_copy_root", "factory_dir", "resolve_local_copy_root"]
