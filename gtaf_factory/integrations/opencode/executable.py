"""Locate the OpenCode binary without ever going through ``cmd.exe``.

On Windows the npm install exposes ``opencode.cmd``, a batch shim. Launching a batch
file routes the arguments (including the task text) through ``cmd.exe``, whose
metacharacter handling cannot be made safe, so the shim is never executed: the native
``opencode.exe`` it wraps is used instead, and a shim without one is refused.
"""

from __future__ import annotations

import shutil
from collections.abc import Mapping
from pathlib import Path

_SHIM_SUFFIXES = {".cmd", ".bat", ".ps1"}


class ExecutableNotFoundError(Exception):
    """OpenCode is not installed, or only reachable through an unsafe shim."""


def resolve_executable(name: str = "opencode", env: Mapping[str, str] | None = None) -> str:
    """Return the path of the native OpenCode executable."""
    found = shutil.which(name, path=env.get("PATH") if env else None)
    if found is None:
        raise ExecutableNotFoundError(f"'{name}' was not found on PATH")
    path = Path(found)
    if path.suffix.lower() not in _SHIM_SUFFIXES:
        return str(path)
    native = path.parent / "node_modules" / "opencode-ai" / "bin" / "opencode.exe"
    if native.is_file():
        return str(native)
    raise ExecutableNotFoundError(
        f"'{found}' is a batch shim and no native opencode.exe was found next to it; "
        "refusing to pass task text through cmd.exe"
    )
