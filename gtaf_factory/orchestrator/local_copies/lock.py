"""The lock that says "a CLI is working in this local copy right now".

An exclusive, non-blocking OS file lock on ``<copy>/.lock``, held only while a CLI process drives a
workflow's delivery half in that copy (or runs a menu action that changes the working tree). The
operating system releases it when the process dies, so there is no stale-lock logic and no PID
probing (which is unsafe on Windows).

Windows locks one byte (``msvcrt.locking``) and POSIX the whole file (``flock``); in both cases two
handles in the same process conflict, which is what makes a menu action refuse a copy the same
session is already using. What is written about the holder lives past byte 16, outside the locked
byte, so another process can read it to say who is using the copy.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any

_INFO_OFFSET = 16
_MAX_INFO_BYTES = 4096


class CopyBusyError(Exception):
    """The local copy is in use; ``holder`` says by which workflow and process, when known."""

    def __init__(self, holder: dict[str, Any] | None = None) -> None:
        self.holder = holder or {}
        who = self.holder.get("workflow_id")
        super().__init__(
            f"the local copy is in use by workflow {str(who)[:8]}"
            if who
            else "the local copy is in use by another process"
        )


def read_holder(path: Path) -> dict[str, Any] | None:
    """Who wrote the lock file last (it may be stale when nobody holds the lock)."""
    try:
        with path.open("rb") as handle:
            handle.seek(_INFO_OFFSET)
            raw = handle.read(_MAX_INFO_BYTES).rstrip(b"\0")
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _lock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


class CopyLock:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self, holder: dict[str, Any] | None = None) -> None:
        """Take the lock or raise ``CopyBusyError``. ``holder``: shown to whoever is refused."""
        if self._fd is not None:
            return
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
        try:
            _lock(fd)
        except OSError:
            os.close(fd)
            raise CopyBusyError(read_holder(self._path)) from None
        self._fd = fd
        info = {"since": datetime.now(UTC).isoformat(), "pid": os.getpid(), **(holder or {})}
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, _INFO_OFFSET, os.SEEK_SET)
            os.write(fd, json.dumps(info, default=str).encode("utf-8")[:_MAX_INFO_BYTES])
        except OSError:
            pass  # the lock is what matters; the note is a courtesy

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            _unlock(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def __enter__(self) -> CopyLock:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()
