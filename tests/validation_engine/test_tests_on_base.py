"""Tests-discriminate (validation_engine/checks/tests_on_base.py) on a real repo, with the
project's tests run by a local pytest in place of the sandbox."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from gtaf_factory.schemas.ci_result import CheckStatus
from gtaf_factory.validation_engine.checks.gates import GateMode
from gtaf_factory.validation_engine.checks.tests_on_base import (
    RULE_NOT_DISCRIMINATING,
    RULE_PRESERVED_FAILS,
    analyse,
    intents_from,
)
from gtaf_factory.validation_engine.checks.tests_on_base import (
    tests_discriminate_check as make_check,
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _run_tests(argv: list[str], workspace: Path) -> tuple[int | None, str]:
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *argv[1:]],
        cwd=workspace,
        # The checkout must stay clean, whatever the machine running the suite has set.
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=120,
    )
    return done.returncode, done.stdout + done.stderr


APP_BASE = "def label(year):\n    return f'{year} CE'\n"
APP_HEAD = "def label(year):\n    return f'{year} CE' if year >= 622 else f'{622 - year} BH'\n"


def _repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "app.py").write_text(APP_BASE, encoding="utf-8")
    (repo / "conftest.py").write_text("", encoding="utf-8")
    (repo / "tests" / "test_old.py").write_text(
        "from app import label\n\ndef test_hijra():\n    assert label(622) == '622 CE'\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


def _commit(repo: Path, files: dict[str, str]) -> None:
    for path, text in files.items():
        (repo / path).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")


def test_a_new_test_that_passes_on_the_base_code_is_reported(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    _commit(
        repo,
        {
            "app.py": APP_HEAD,
            # Only asserts what the old code already did: it cannot tell the change apart.
            "tests/test_new.py": "from app import label\n\ndef test_x():\n    assert label(630) == '630 CE'\n",  # noqa: E501
        },
    )
    findings, outcomes, skip = analyse(repo, base, ["pytest"], _run_tests, {})
    assert skip is None
    assert [(o.path, o.intent, o.passed_on_base) for o in outcomes] == [
        ("tests/test_new.py", "new_behaviour", True)
    ]
    assert [f.rule for f in findings] == [RULE_NOT_DISCRIMINATING]
    # The checkout is restored: the head code is back.
    assert (repo / "app.py").read_text(encoding="utf-8") == APP_HEAD
    assert _git(repo, "status", "--porcelain") == ""


def test_a_discriminating_test_passes_the_check(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    _commit(
        repo,
        {
            "app.py": APP_HEAD,
            "tests/test_new.py": "from app import label\n\ndef test_bh():\n    assert label(570) == '52 BH'\n",  # noqa: E501
        },
    )
    findings, outcomes, _ = analyse(repo, base, ["pytest"], _run_tests, {})
    assert findings == [] and outcomes[0].passed_on_base is False


def test_a_preserved_behaviour_test_that_fails_on_the_base_is_reported(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    # The change rewrites the old test to assert a new output, calling it "unchanged".
    _commit(
        repo,
        {
            "app.py": "def label(year):\n    return f'{year} CE | 1 AH'\n",
            "tests/test_old.py": "from app import label\n\ndef test_hijra_unchanged():\n    assert label(622) == '622 CE | 1 AH'\n",  # noqa: E501
        },
    )
    ledger = {
        "status": "ok",
        "tests": [{"file": "tests/test_old.py", "name": "x", "intent": "preserved_behaviour"}],
    }
    findings, _, _ = analyse(repo, base, ["pytest"], _run_tests, intents_from(ledger, None))
    assert [f.rule for f in findings] == [RULE_PRESERVED_FAILS]


def test_the_host_check_is_advisory_and_skips_without_tests(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    _commit(repo, {"app.py": APP_HEAD})
    check = make_check(
        mode=GateMode.ADVISORY,
        test_argv=["pytest"],
        run_tests=_run_tests,
        base_branch=None,
        base_candidates=[base],
    )
    assert check is not None
    result, findings = check(repo)
    assert result.status is CheckStatus.SKIPPED and findings == []
    assert (
        make_check(mode=GateMode.OFF, test_argv=["pytest"], run_tests=_run_tests, base_branch=None)
        is None
    )
