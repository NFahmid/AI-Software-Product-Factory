from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from gtaf_factory.agents.engineer.models import CodingTask
from gtaf_factory.integrations.opencode import OpenCodeHarness
from tests.agents.engineer.conftest import make_task

FAKE_OPENCODE = Path(__file__).parent / "fake_opencode.py"


def git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    git(path, "commit", "-q", "--allow-empty", "-m", "init")
    return path


def pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes

        process = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFO
        if not process:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(process, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(process)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return init_repo(tmp_path / "workspace")


@pytest.fixture
def harness() -> OpenCodeHarness:
    return OpenCodeHarness(command=[sys.executable, str(FAKE_OPENCODE)], grace_seconds=1.0)


@pytest.fixture
def task_for() -> Callable[..., CodingTask]:
    def build(instructions: str, **overrides: Any) -> CodingTask:
        fields: dict[str, Any] = {"instructions": instructions, "timeout_seconds": 30}
        fields.update(overrides)
        return make_task(**fields)

    return build
