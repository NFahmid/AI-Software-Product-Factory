"""Colour for the scripts' output: green passes, red failures, blue suggestions, yellow warnings.

Only a real terminal gets escape codes; a pipe gets exactly the plain text it got before.
"""

from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path

import pytest

from gtaf_factory.factory_common import colour
from gtaf_factory.factory_common.colour import badge, colour_enabled, highlight, hint, paint
from gtaf_factory.policy_engine.__main__ import main as policy_main
from gtaf_factory.scripts.preflight import FAIL, HINTS, PASS, Preflight

GREEN, RED, BLUE, YELLOW = "\x1b[32m", "\x1b[31m", "\x1b[94m", "\x1b[33m"


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("NO_COLOR", "FORCE_COLOR", "TERM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(colour, "_windows_ready", True)  # no console calls in tests


def test_a_pipe_or_file_gets_plain_text() -> None:
    assert colour_enabled(io.StringIO()) is False
    assert paint("PASS", "pass", stream=io.StringIO()) == "PASS"
    assert badge("FAIL", stream=io.StringIO()) == "[FAIL]"
    assert highlight("step FAILED", stream=io.StringIO()) == "step FAILED"


def test_a_terminal_gets_the_colours_the_scripts_promise() -> None:
    tty = Terminal()
    assert paint("ok", "pass", stream=tty) == f"{GREEN}ok\x1b[0m"
    assert paint("no", "fail", stream=tty) == f"{RED}no\x1b[0m"
    assert paint("do this", "hint", stream=tty) == f"{BLUE}do this\x1b[0m"
    assert paint("careful", "warn", stream=tty) == f"{YELLOW}careful\x1b[0m"
    assert badge("PASS", stream=tty).startswith(GREEN)
    assert badge("FAIL", stream=tty).startswith(RED)
    assert badge("SKIP", stream=tty).startswith(YELLOW)
    assert hint("fix: x", stream=tty).startswith(BLUE)


def test_no_color_wins_over_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("FORCE_COLOR", "1")

    assert colour_enabled(Terminal()) is False
    assert paint("x", "pass", stream=Terminal()) == "x"


def test_force_color_colours_a_pipe_and_a_dumb_terminal_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert colour_enabled(io.StringIO()) is True

    monkeypatch.delenv("FORCE_COLOR")
    monkeypatch.setenv("TERM", "dumb")
    assert colour_enabled(Terminal()) is False


def test_an_unknown_kind_or_empty_text_is_left_alone() -> None:
    assert paint("x", "nonsense", stream=Terminal()) == "x"
    assert paint("", "pass", stream=Terminal()) == ""


def test_highlight_colours_whole_status_words_and_suggestion_lines_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FORCE_COLOR", "1")
    text = (
        "baseline PASS\nlint FAILED\nnote SKIPPED here\n  next   fix the test\n"
        "compassion failure-ish"
    )

    shown = highlight(text).split("\n")

    assert f"{GREEN}PASS\x1b[0m" in shown[0]
    assert f"{RED}FAILED\x1b[0m" in shown[1]
    assert f"{YELLOW}SKIPPED\x1b[0m" in shown[2]
    assert shown[3].startswith(BLUE)
    assert shown[4] == "compassion failure-ish"  # lower-case words and substrings are not touched


# ----- the policy CLI --------------------------------------------------------------------------


def run_policy(monkeypatch: pytest.MonkeyPatch, capsys, *argv: str, terminal: bool) -> str:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: terminal, raising=False)
    policy_main(list(argv))
    return capsys.readouterr().out


def test_the_policy_cli_keeps_json_for_a_pipe(monkeypatch, capsys) -> None:
    out = run_policy(
        monkeypatch,
        capsys,
        "check-command",
        "--context",
        "validation",
        "--",
        "pytest",
        "-q",
        terminal=False,
    )

    assert json.loads(out)["allowed"] is True
    assert "\x1b[" not in out


def test_the_policy_cli_is_readable_and_coloured_on_a_terminal(monkeypatch, capsys) -> None:
    monkeypatch.setenv("FORCE_COLOR", "1")

    denied = run_policy(
        monkeypatch,
        capsys,
        "check-command",
        "--context",
        "validation",
        "--",
        "curl",
        "http://x",
        terminal=True,
    )
    allowed = run_policy(
        monkeypatch,
        capsys,
        "check-command",
        "--context",
        "validation",
        "--",
        "pytest",
        "-q",
        terminal=True,
    )

    assert f"{RED}DENIED\x1b[0m" in denied and "rule command.denied_executable" in denied
    assert f"{BLUE}  fix:" in denied  # the suggestion is blue
    assert f"{GREEN}ALLOWED\x1b[0m" in allowed


def test_json_can_be_asked_for_on_a_terminal(monkeypatch, capsys) -> None:
    out = run_policy(
        monkeypatch,
        capsys,
        "check-command",
        "--context",
        "validation",
        "--json",
        "--",
        "pytest",
        terminal=True,
    )

    assert json.loads(out)["allowed"] is True


def test_the_self_check_lists_each_check_with_its_colour(monkeypatch, capsys) -> None:
    monkeypatch.setenv("FORCE_COLOR", "1")

    out = run_policy(monkeypatch, capsys, "selfcheck", terminal=True)

    assert f"{GREEN}[PASS]\x1b[0m invariants" in out
    assert f"{GREEN}Self-check PASSED" in out


# ----- the preflight ---------------------------------------------------------------------------


def test_every_preflight_check_has_a_suggestion() -> None:
    source = Path("gtaf_factory/scripts/preflight.py").read_text(encoding="utf-8")
    names = set(re.findall(r'pf\.run\(\s*"([^"]+)"', source))

    assert names and names <= set(HINTS)


def test_a_failed_check_carries_its_suggestion_and_a_passed_one_does_not() -> None:
    pf = Preflight(repo=None, branch_prefix_expected="ai-factory/", budget_usd=None, image=None)

    pf.run("docker daemon", lambda: (FAIL, "Docker daemon not reachable"))
    pf.run("sandbox image", lambda: (PASS, "image exists"))
    pf.run("opencode in sandbox image", lambda: (PASS, "ok"), needs=("docker daemon",))

    failed, passed, skipped = pf.results
    assert failed.hint == HINTS["docker daemon"] and "Docker Desktop" in failed.hint
    assert passed.hint == ""
    assert skipped.status == "SKIP" and skipped.hint == ""
