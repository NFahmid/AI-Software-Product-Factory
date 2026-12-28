"""Test counts from a test runner's own summary, for any common stack.

The engineering step read every test run with a pytest-only parser, so a Flutter, Jest or Go run
recorded no counts at all (an MR showed "Tests: Passed" with nothing behind it; audit of
six Flutter merge requests). This reads the summary each runner prints by default, without asking the
repository to change its test command (no ``--reporter json`` is imposed):

* pytest       ``12 passed, 1 failed, 2 errors in 3.2s``
* flutter/dart ``00:05 +9 ~1 -2: Some tests failed.`` / ``+9: All tests passed!``
* jest         ``Tests:       2 failed, 10 passed, 12 total``
* vitest       ``Tests  2 failed | 10 passed (12)``
* node --test  ``# pass 5`` / ``# fail 0``
* go test -v   one ``--- PASS:`` / ``--- FAIL:`` line per test

``parse_test_counts`` returns ``(passed, failed, errors)``, each ``None`` when the output does not
say; it never raises.
"""

from __future__ import annotations

import re
from collections.abc import Callable

Counts = tuple[int | None, int | None, int | None]

_TAIL_CHARS = 8000

_DART_RE = re.compile(
    r"\+(?P<passed>\d+)(?: ~(?P<skipped>\d+))?(?: -(?P<failed>\d+))?: "
    r"(?:All tests passed|Some tests failed|All tests skipped)"
)
_JEST_RE = re.compile(r"^Tests:\s+(?P<body>.*\d+ total)\s*$", re.M)
_VITEST_RE = re.compile(r"^\s*Tests\s+(?P<body>[^\n]*?\(\d+\))\s*$", re.M)
_NODE_PASS_RE = re.compile(r"^# pass (\d+)\s*$", re.M)
_NODE_FAIL_RE = re.compile(r"^# fail (\d+)\s*$", re.M)
_GO_PASS_RE = re.compile(r"^\s*--- PASS: ", re.M)
_GO_FAIL_RE = re.compile(r"^\s*--- FAIL: ", re.M)
_PYTEST_WORDS = r"passed|failed|errors?|skipped|xfailed|xpassed|warnings?|deselected"
_PYTEST_SUMMARY_RE = re.compile(
    rf"(?:=+ )?(?P<body>(?:\d+ (?:{_PYTEST_WORDS})(?:, )?)+) in [\d.]+s"
)


def _count(body: str, word: str) -> int | None:
    match = re.search(rf"(\d+) {word}", body)
    return int(match.group(1)) if match else None


def _dart(tail: str) -> Counts | None:
    found = _DART_RE.findall(tail)
    if not found:
        return None
    passed, _skipped, failed = found[-1]
    return int(passed), int(failed or 0), 0


def _jest(tail: str) -> Counts | None:
    found = _JEST_RE.findall(tail)
    if not found:
        return None
    body = found[-1]
    return _count(body, "passed") or 0, _count(body, "failed") or 0, 0


def _vitest(tail: str) -> Counts | None:
    found = _VITEST_RE.findall(tail)
    if not found:
        return None
    body = found[-1]
    if "passed" not in body and "failed" not in body:
        return None
    return _count(body, "passed") or 0, _count(body, "failed") or 0, 0


def _node(tail: str) -> Counts | None:
    passes, fails = _NODE_PASS_RE.findall(tail), _NODE_FAIL_RE.findall(tail)
    if not passes and not fails:
        return None
    return int(passes[-1]) if passes else 0, int(fails[-1]) if fails else 0, 0


def _go(output: str) -> Counts | None:
    passed, failed = len(_GO_PASS_RE.findall(output)), len(_GO_FAIL_RE.findall(output))
    if not passed and not failed:
        return None
    return passed, failed, 0


def _pytest(tail: str) -> Counts | None:
    found = _PYTEST_SUMMARY_RE.findall(tail)
    if not found:
        return None
    body = found[-1]
    errors = _count(body, "errors") or _count(body, "error")
    return _count(body, "passed") or 0, _count(body, "failed") or 0, errors or 0


_PARSERS: tuple[Callable[[str], Counts | None], ...] = (_pytest, _dart, _jest, _vitest, _node)


def parse_test_counts(output: str) -> Counts:
    """``(passed, failed, errors)`` from a test run's output; ``(None, None, None)`` if unknown."""
    try:
        tail = output[-_TAIL_CHARS:]
        for parser in _PARSERS:
            counts = parser(tail)
            if counts is not None:
                return counts
        go = _go(output)  # per-test lines can be anywhere in the output, not only the tail
        if go is not None:
            return go
    except Exception:  # noqa: BLE001 - counting is best effort; a run's outcome never depends on it
        pass
    return None, None, None
