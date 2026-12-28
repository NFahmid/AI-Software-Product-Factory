"""A browser or file manager the CLI opens must never write into the CLI's terminal.

A Brave window started with ``webbrowser.open`` stayed attached to the terminal and printed a
``Device registration failed`` error every 30 seconds; each line left a copy of the live pipeline
panel behind and drew the end-of-workflow menu out of place.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from gtaf_factory.cli import desktop_open

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="uses xdg-open/open")


def _noisy_opener(tmp_path: Path) -> tuple[Path, Path]:
    """A stand-in for xdg-open that behaves like a chatty browser, and records what it saw."""
    seen = tmp_path / "seen.txt"
    script = tmp_path / "opener"
    script.write_text(
        "#!/bin/sh\n"
        'echo "ERROR: Device registration failed" >&2\n'
        'echo "stdout noise"\n'
        f'if [ -t 0 ] || [ -t 1 ] || [ -t 2 ]; then echo tty > "{seen}"; '
        f'else echo "$1" > "{seen}"; fi\n'
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script, seen


def _wait_for(path: Path) -> str:
    for _ in range(100):
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        time.sleep(0.05)
    raise AssertionError("the opener never ran")


def test_the_browser_gets_no_terminal_and_prints_nothing_here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    opener, seen = _noisy_opener(tmp_path)
    monkeypatch.setattr(desktop_open, "_opener", lambda: str(opener))

    assert desktop_open.open_url("http://127.0.0.1:1/w/x") is True

    assert _wait_for(seen) == "http://127.0.0.1:1/w/x"
    out, err = capfd.readouterr()
    assert "Device registration" not in err and "stdout noise" not in out


def test_a_folder_opens_the_same_detached_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    opener, seen = _noisy_opener(tmp_path)
    monkeypatch.setattr(desktop_open, "_opener", lambda: str(opener))

    assert desktop_open.open_folder(tmp_path) is True

    assert _wait_for(seen) == str(tmp_path)
    assert capfd.readouterr() == ("", "")


def test_the_opener_runs_in_its_own_session_with_no_inherited_streams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    class FakePopen:
        def __init__(self, argv: list[str], **kwargs: object) -> None:
            calls.append({"argv": argv, **kwargs})

        def wait(self) -> int:
            return 0

    monkeypatch.setattr(desktop_open, "_opener", lambda: "/usr/bin/xdg-open")
    monkeypatch.setattr(subprocess, "Popen", FakePopen)

    assert desktop_open.open_url("http://x") is True
    (call,) = calls
    assert call["argv"] == ["/usr/bin/xdg-open", "http://x"]
    for stream in ("stdin", "stdout", "stderr"):
        assert call[stream] == subprocess.DEVNULL
    assert call["start_new_session"] is True


def test_without_an_opener_it_falls_back_to_webbrowser(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(desktop_open, "_opener", lambda: None)
    monkeypatch.setattr(desktop_open.webbrowser, "open", lambda url: opened.append(url) or True)

    assert desktop_open.open_url("http://x") is True
    assert opened == ["http://x"]
    assert desktop_open.open_folder(Path(os.sep)) is False
