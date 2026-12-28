"""Run a command with a hard timeout and kill its whole process tree on expiry.

POSIX: the child gets its own session, so ``killpg`` reaches every descendant:
SIGTERM, a short grace period, then SIGKILL. Windows: the child gets its own process
group and the tree is ended with ``taskkill /T /F`` (there is no gentle step there).
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_GRACE_SECONDS = 3.0


@dataclass(frozen=True, slots=True)
class ProcessOutcome:
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool
    # Runtime-specific facts (container id, image, limits, ...); empty for host runs.
    detail: dict[str, Any] = field(default_factory=dict)


def run_process(
    command: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_seconds: float,
    grace_seconds: float = DEFAULT_GRACE_SECONDS,
) -> ProcessOutcome:
    """Run ``command`` (an argument list, never a shell string) and always reap it.

    stdin is closed, so nothing can block waiting for input. Raises ``OSError`` if the
    process cannot be started. On timeout the whole tree is killed and the output
    captured so far is returned with ``timed_out=True``.
    """
    popen_kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True
    process = subprocess.Popen(  # noqa: S603 - argument list, no shell
        list(command),
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **popen_kwargs,
    )
    try:
        out, err = process.communicate(timeout=timeout_seconds)
        return ProcessOutcome(process.returncode, _decode(out), _decode(err), False)
    except subprocess.TimeoutExpired as first:
        kill_process_tree(process, grace_seconds)
        out, err = first.stdout, first.stderr  # what was captured before the kill
        try:
            out, err = process.communicate(timeout=grace_seconds + 2)
        except subprocess.TimeoutExpired as second:
            # A descendant that escaped the group still holds the pipes: keep what we have.
            out, err = second.stdout or out, second.stderr or err
            for pipe in (process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()
        return ProcessOutcome(process.returncode, _decode(out), _decode(err), True)
    except BaseException:  # KeyboardInterrupt / SystemExit: clean up, then propagate
        kill_process_tree(process, grace_seconds)
        raise


def kill_process_tree(process: subprocess.Popen[bytes], grace_seconds: float) -> None:
    """Terminate ``process`` and all of its descendants, escalating to a hard kill."""
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            process.kill()
    else:
        _signal_group(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=grace_seconds)
        except subprocess.TimeoutExpired:
            pass
        # The leader may have exited while descendants live on: always finish the group.
        _signal_group(process.pid, signal.SIGKILL)
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()


def _signal_group(pgid: int, sig: int) -> None:
    if sys.platform == "win32":  # pragma: no cover - POSIX only
        return
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _decode(data: bytes | None) -> str:
    return (data or b"").decode("utf-8", errors="replace")
