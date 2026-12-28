"""The changes already on the feature branch, for a correction iteration's task.

From iteration 2 the workspace holds the feature branch with the previous iteration's commits. A
summary and a budgeted diff against the base branch let the Engineering Agent start from that work
instead of exploring the whole repository again. Read-only (``git diff``), redacted, and never an
error: when git cannot produce it, the task simply goes without.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from gtaf_factory.factory_common.redaction import redact_secrets

BRANCH_DIFF_MAX_CHARS = 12_000
GIT_TIMEOUT_SECONDS = 15
_GIT_ENV_NAMES = ("PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR", "LANG")


def _git(workspace: Path, *args: str) -> str | None:
    env = {name: os.environ[name] for name in _GIT_ENV_NAMES if name in os.environ}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    try:
        done = subprocess.run(  # noqa: S603, S607 - fixed argument list, no shell
            ["git", "-c", "core.fsmonitor=false", *args],
            cwd=workspace,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.decode("utf-8", errors="replace")


def branch_changes(
    workspace: Path, base_branch: str, max_chars: int = BRANCH_DIFF_MAX_CHARS
) -> str:
    """``--stat`` and patch of HEAD against ``origin/<base_branch>``; "" when unavailable."""
    if not base_branch or base_branch.startswith("-") or any(c.isspace() for c in base_branch):
        return ""
    base = f"refs/remotes/origin/{base_branch}"
    common = ("diff", "--no-color", "--no-ext-diff", base, "HEAD", "--")
    stat = _git(workspace, "diff", "--no-color", "--stat", base, "HEAD", "--")
    patch = _git(workspace, *common)
    if not patch or not patch.strip():
        return ""
    text = redact_secrets((stat or "").rstrip() + "\n\n" + patch)
    if len(text) <= max_chars:
        return text.strip()
    kept = text[: max(0, max_chars - 60)].rstrip()
    return f"{kept}\n[truncated: {len(text) - len(kept)} characters omitted]"


__all__ = ["BRANCH_DIFF_MAX_CHARS", "branch_changes"]
