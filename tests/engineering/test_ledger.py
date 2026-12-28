"""The Engineer's change ledger (orchestrator/engineer/ledger.py)."""

from __future__ import annotations

import json
from pathlib import Path

from gtaf_factory.orchestrator.engineer.ledger import (
    LEDGER_RELATIVE,
    read_ledger,
    unexplained_files,
)
from gtaf_factory.prompts.engineer import CURRENT_TEMPLATE_VERSION
from gtaf_factory.prompts.engineer.v9 import LEDGER_PATH


def _write(root: Path, text: str) -> None:
    path = root / LEDGER_RELATIVE
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")


def test_a_missing_or_malformed_ledger_is_recorded_not_raised(tmp_path: Path) -> None:
    assert read_ledger(tmp_path) == {"status": "missing"}
    _write(tmp_path, "{not json")
    assert read_ledger(tmp_path) == {"status": "malformed"}


def test_the_ledger_is_cleaned_to_its_shape(tmp_path: Path) -> None:
    _write(
        tmp_path,
        json.dumps(
            {
                "files": [{"path": "lib/a.dart", "reason": "AC1"}, {"reason": "no path"}],
                "behaviour_changes": [{"target": "ep:screen:X", "before": "a", "after": "b"}],
                "tests": [
                    {"file": "test/a_test.dart", "name": "shows", "intent": "new_behaviour"},
                    {"file": "test/b_test.dart", "name": "keeps", "intent": "maybe"},
                ],
                "extra": "ignored",
            }
        ),
    )
    ledger = read_ledger(tmp_path)
    assert ledger["status"] == "ok"
    assert ledger["files"] == [{"path": "lib/a.dart", "reason": "AC1"}]
    assert ledger["tests"][1] == {"file": "test/b_test.dart", "name": "keeps"}
    assert unexplained_files(ledger, ["lib/a.dart", "lib/b.dart"]) == ["lib/b.dart"]


def test_the_prompt_and_the_reader_agree_on_the_path() -> None:
    assert Path(LEDGER_PATH) == LEDGER_RELATIVE
    assert CURRENT_TEMPLATE_VERSION == "engineer-task-v13"


def test_the_checklist_is_read_and_its_bad_rows_are_found(tmp_path: Path) -> None:
    from gtaf_factory.orchestrator.engineer.ledger import checklist_problems

    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "a.dart").write_text("line1\nline2\nline3\n", encoding="utf-8")
    _write(
        tmp_path,
        json.dumps(
            {
                "checklist": [
                    {"id": "AC1", "evidence": "lib/a.dart:2", "test": "test/a_test.dart::shows"},
                    {"id": "AC2", "evidence": "", "gap": "needs a design decision"},
                    {"id": "AC3", "evidence": "", "gap": ""},
                    {"id": "AC4", "evidence": "lib/missing.dart:1"},
                    {"id": "AC5", "evidence": "lib/a.dart:99"},
                    {"id": "AC6", "evidence": "../outside.dart:1"},
                    {"evidence": "no id"},
                ]
            }
        ),
    )
    ledger = read_ledger(tmp_path)
    assert [c["id"] for c in ledger["checklist"]] == ["AC1", "AC2", "AC3", "AC4", "AC5", "AC6"]
    problems = dict(checklist_problems(ledger, tmp_path))
    assert set(problems) == {"AC3", "AC4", "AC5", "AC6"}
    assert "neither evidence nor a stated gap" in problems["AC3"]
    assert "does not exist" in problems["AC4"] and "past the end" in problems["AC5"]
    assert "outside the repository" in problems["AC6"]
    assert checklist_problems({"status": "missing"}, tmp_path) == []
