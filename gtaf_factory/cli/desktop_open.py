"""Open a link or a folder in the user's desktop apps without tying them to the CLI's terminal.

``webbrowser.open`` starts the browser with the CLI's own stdout and stderr. A browser that was not
already running then stays a child of the terminal and prints its own log lines into it (Chromium
browsers repeat a ``Device registration failed`` error every 30 seconds). Each such line lands in
the middle of the live pipeline panel or an open menu: the panel is left behind as a copy and the
menu is drawn out of place. Here the opener (``xdg-open`` on Linux, ``open`` on macOS) and so the
browser it starts get no terminal at all: empty stdin, stdout/stderr to /dev/null, own session.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

_DETACHED: dict[str, object] = {
    "stdin": subprocess.DEVNULL,
    "stdout": subprocess.DEVNULL,
    "stderr": subprocess.DEVNULL,
    "start_new_session": True,
    "close_fds": True,
}


def _opener() -> str | None:
    if sys.platform == "win32":
        return None  # os.startfile / webbrowser hand over to the shell; nothing writes here
    return shutil.which("open" if sys.platform == "darwin" else "xdg-open")


def _launch(argv: list[str]) -> bool:
    try:
        proc = subprocess.Popen(argv, **_DETACHED)  # type: ignore[call-overload]  # noqa: S603
    except OSError:
        return False
    # Reap the opener when it exits (it usually hands over at once) without waiting for it here.
    threading.Thread(target=proc.wait, name="desktop-open", daemon=True).start()
    return True


def open_url(url: str) -> bool:
    """Open ``url`` in the default browser. False when it could not be done."""
    opener = _opener()
    if opener is not None and _launch([opener, url]):
        return True
    try:
        return bool(webbrowser.open(url))
    except Exception:  # noqa: BLE001 - the URL is printed anyway
        return False


def open_folder(path: Path) -> bool:
    """Open a folder in the file manager. False when it could not be done."""
    if sys.platform == "win32":
        try:
            os.startfile(str(path))  # noqa: S606 - a folder path; opens the file manager
        except OSError:
            return False
        return True
    opener = _opener()
    return opener is not None and _launch([opener, str(path)])
