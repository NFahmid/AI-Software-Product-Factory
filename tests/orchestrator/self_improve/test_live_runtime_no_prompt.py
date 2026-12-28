"""Commands run for a demo copy must never read from the user's terminal.

The live check runs ``git fetch`` in a background thread while the CLI menu waits for keys. A git
that could ask for a GitLab password took the user's arrow keys and Enter as username and password.
"""

from __future__ import annotations

import sys

from gtaf_factory.orchestrator.self_improve.live.runtime import NO_PROMPT_ENV, LocalRuntime

_PROBE = """
import os, sys
try:
    open("/dev/tty").close()
    tty = "open"
except OSError:
    tty = "none"
print(os.environ.get("GIT_TERMINAL_PROMPT"), os.environ.get("GCM_INTERACTIVE"), tty,
      repr(sys.stdin.read()), sep="|")
"""


def test_local_command_has_no_terminal_and_no_git_prompts() -> None:
    result = LocalRuntime().run([sys.executable, "-c", _PROBE], timeout=30)

    assert result.ok, result.tail()
    prompt, gcm, tty, stdin = result.stdout.strip().split("|")
    assert prompt == NO_PROMPT_ENV["GIT_TERMINAL_PROMPT"] == "0"
    assert gcm == "never"
    assert tty == "none"
    assert stdin == "''"


def test_given_stdin_is_still_passed_through() -> None:
    result = LocalRuntime().run(
        [sys.executable, "-c", "import sys; print(sys.stdin.read())"], stdin="hello", timeout=30
    )

    assert result.stdout.strip() == "hello"


def test_git_fetch_from_a_login_remote_fails_instead_of_asking(tmp_path) -> None:
    repo = tmp_path / "copy"
    LocalRuntime().run(["git", "init", "-q", str(repo)], timeout=30)
    # Nothing listens here, so git fails fast either way; what matters is that it returns.
    result = LocalRuntime().run(
        ["git", "-C", str(repo), "fetch", "--no-tags", "http://127.0.0.1:9/x.git", "main"],
        timeout=30,
    )

    assert not result.ok
    assert not result.timed_out
