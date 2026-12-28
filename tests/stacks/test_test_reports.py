"""Test counts from each common runner's summary (stacks/adapters/test_reports.py)."""

from __future__ import annotations

import pytest

from gtaf_factory.stacks.adapters.test_reports import parse_test_counts

FLUTTER_PASS = """\
00:00 +0: loading /tmp/p/test/widget_test.dart
00:03 +8: renders a BCE year without a Hijri reference
00:05 +9: All tests passed!
"""

FLUTTER_FAIL = """\
00:02 +3: test one
00:04 +5 ~1 -2: Some tests failed.
"""

JEST = """\
PASS src/a.test.ts
FAIL src/b.test.ts
Test Suites: 1 failed, 1 passed, 2 total
Tests:       2 failed, 10 passed, 12 total
Snapshots:   0 total
"""

VITEST = """\
 Test Files  1 failed | 3 passed (4)
      Tests  2 failed | 10 passed (12)
   Start at  10:00:00
"""

NODE = "TAP version 13\n# tests 6\n# suites 0\n# pass 5\n# fail 1\n# cancelled 0\n"

GO = """\
=== RUN   TestA
--- PASS: TestA (0.00s)
=== RUN   TestB
--- FAIL: TestB (0.00s)
=== RUN   TestC
--- PASS: TestC (0.00s)
FAIL
"""

PYTEST = "....F\n=========== 4 passed, 1 failed, 2 errors in 3.21s ===========\n"


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (FLUTTER_PASS, (9, 0, 0)),
        (FLUTTER_FAIL, (5, 2, 0)),
        (JEST, (10, 2, 0)),
        (VITEST, (10, 2, 0)),
        (NODE, (5, 1, 0)),
        (GO, (2, 1, 0)),
        (PYTEST, (4, 1, 2)),
        ("====== 17 passed in 0.52s ======", (17, 0, 0)),
    ],
)
def test_each_runner_summary_is_read(output: str, expected: tuple[int, int, int]) -> None:
    assert parse_test_counts(output) == expected


def test_unknown_output_gives_no_counts() -> None:
    assert parse_test_counts("compiling...\ndone\n") == (None, None, None)
    assert parse_test_counts("") == (None, None, None)
