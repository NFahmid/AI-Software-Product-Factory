"""Put a clone back to a known commit and a clean tree, before a step is retried.

A retry must start from the same state as the first attempt, so whatever the failed attempt left
behind (edited files, new files, caches) is discarded. This runs on the trusted side after the
untrusted step: the container could not write ``.git`` (it is mounted read-only), hooks are
disabled for the command and no credential is in the environment. The result is *verified*:
``True`` only when ``HEAD`` is the expected commit and the tree has no changes, so a caller can
refuse to retry when it could not get back to a clean state.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

_GIT_TIMEOUT_SECONDS = 60
_PASS_THROUGH = ("PATH", "SYSTEMROOT", "HOME", "USERPROFILE", "TMPDIR", "TEMP", "TMP")
_SHA = re.compile(r"[0-9a-f]{7,64}")


def _env() -> dict[str, str]:
    env = {name: os.environ[name] for name in _PASS_THROUGH if name in os.environ}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_CONFIG_NOSYSTEM="1")
    return env


def _git(args: list[str], repo: Path) -> subprocess.CompletedProcess[bytes]:
    no_hooks = repo / ".git" / "ai-factory-no-hooks"  # does not exist: git finds no hook there
    return subprocess.run(  # noqa: S603 - argument list, no shell
        [
            "git",
            "-c",
            "core.fsmonitor=false",
            "-c",
            f"core.hooksPath={no_hooks.as_posix()}",
            *args,
        ],
        cwd=repo,
        env=_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=_GIT_TIMEOUT_SECONDS,
        check=False,
    )


def reset_workspace(repo: Path, base_sha: str) -> bool:
    """Reset ``repo`` to ``base_sha`` and remove untracked and ignored files; verify the result."""
    if not _SHA.fullmatch(base_sha):
        return False
    try:
        if _git(["reset", "--hard", base_sha], repo).returncode != 0:
            return False
        if _git(["clean", "-ffdx"], repo).returncode != 0:
            return False
        head = _git(["rev-parse", "HEAD"], repo)
        status = _git(["status", "--porcelain", "--untracked-files=all"], repo)
    except (OSError, subprocess.SubprocessError):
        return False
    return (
        head.returncode == 0
        and head.stdout.decode().strip() == base_sha
        and status.returncode == 0
        and not status.stdout.strip()
    )
