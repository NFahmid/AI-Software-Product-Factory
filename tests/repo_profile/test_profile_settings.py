"""The settings the profile step reads must exist, or its grounding facts silently disappear.

``agents/repo_profile/facts.py`` reads ``settings.profile_data_samples_enabled`` inside a try block
that logs and carries on. A missing setting therefore did not fail a run: it produced a profile
without grounding facts, which the PM and Design agents then had to guess.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from gtaf_factory.agents.repo_profile.facts import collect_facts
from gtaf_factory.database.config import Settings


def test_samples_are_on_by_default() -> None:
    assert Settings().profile_data_samples_enabled is True


def test_collecting_a_repository_never_loses_its_grounding_facts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("def f() -> int:\n    return 1\n", encoding="utf-8")
    (root / "README.md").write_text("# demo\n", encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        collect_facts(root)

    assert "grounding facts could not be collected" not in caplog.text
