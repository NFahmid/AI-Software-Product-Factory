"""Read-only patch of what changed in a clone, kept as evidence when a run ends without a push.

Used to keep the agent's work as an artefact. Only ``git diff`` and ``git ls-files`` run, in a
minimal environment without any credential; nothing in the repository is written. The caller
redacts the text before storing it.

``base`` makes the patch cover *everything since that commit*, committed or not: after a push
was rejected, the work lives in a local commit, and ``git diff HEAD`` would show nothing.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

_GIT_TIMEOUT_SECONDS = 30
_PASS_THROUGH = ("PATH", "SYSTEMROOT", "HOME", "USERPROFILE", "TMPDIR", "TEMP", "TMP")
_SHA = re.compile(r"[0-9a-f]{7,64}")


def _env() -> dict[str, str]:
    env = {name: os.environ[name] for name in _PASS_THROUGH if name in os.environ}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_CONFIG_NOSYSTEM="1")
    return env


def _git(args: list[str], repo: Path) -> bytes:
    done = subprocess.run(  # noqa: S603 - argument list, no shell
        ["git", "-c", "core.quotepath=off", "-c", "core.fsmonitor=false", *args],
        cwd=repo,
        env=_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=_GIT_TIMEOUT_SECONDS,
        check=False,
    )
    return done.stdout


def workspace_patch(
    repo: Path, *, max_bytes: int = 200_000, base: str | None = None
) -> tuple[str, bool]:
    """``(patch, truncated)``: tracked changes against ``base`` (default ``HEAD``) plus every
    untracked file."""
    if base is not None and not _SHA.fullmatch(base):
        raise ValueError("base must be a commit SHA")
    chunks = [_git(["diff", base or "HEAD", "--no-color", "--no-ext-diff"], repo)]
    untracked = _git(["ls-files", "--others", "--exclude-standard", "-z"], repo)
    for name in (n for n in untracked.decode("utf-8", "replace").split("\0") if n):
        chunks.append(_git(["diff", "--no-index", "--no-color", "--", "/dev/null", name], repo))
    data = b"".join(chunks)
    truncated = len(data) > max_bytes
    return data[:max_bytes].decode("utf-8", "replace"), truncated


def committed_patch(
    repo: Path, *, base: str, commit: str, max_bytes: int = 200_000
) -> tuple[str, bool]:
    """``(patch, truncated)`` of exactly what ``commit`` holds on top of ``base``.

    Unlike ``workspace_patch`` nothing left lying in the workspace is included. Binary files are
    written out in full, so ``git apply`` on ``base`` rebuilds the commit without any remote.
    """
    if not _SHA.fullmatch(base) or not _SHA.fullmatch(commit):
        raise ValueError("base and commit must be commit SHAs")
    data = _git(["diff", base, commit, "--binary", "--no-color", "--no-ext-diff"], repo)
    return data[:max_bytes].decode("utf-8", "replace"), len(data) > max_bytes
