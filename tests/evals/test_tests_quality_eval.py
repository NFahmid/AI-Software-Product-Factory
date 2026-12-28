"""The deterministic detection eval runs end to end on a tiny local fixture (no network)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from gtaf_factory.evals.tests_quality.run import evaluate


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_the_eval_detects_a_recorded_defect_and_reports_profile_facts(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "lib" / "model").mkdir(parents=True)
    (repo / "lib" / "model" / "Event.dart").write_text(
        "class Event {\n  int? year;\n}\n", encoding="utf-8", newline="\n"
    )
    (repo / "lib" / "p.dart").write_text("init() {\n  load();\n}\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "lib" / "p.dart").write_text(
        "init() {\n  try {\n    load();\n  } catch (e) {\n    print(e);\n  }\n}\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "commit", "-q", "-am", "swallow")
    head = _git(repo, "rev-parse", "HEAD")

    dataset = {
        "base_sha": base,
        "profile_expectations": [{"path": "lib/model/Event.dart", "symbol": "Event.year: int?"}],
        "cases": [
            {
                "mr": 1,
                "head_sha": head,
                "known_defects": [
                    {
                        "id": "1-D1",
                        "location": "lib/p.dart",
                        "detectable_by": ["diff_hygiene"],
                        "rule": "DH-02",
                    },
                    {"id": "1-D2", "location": "lib/p.dart", "detectable_by": ["runtime"]},
                ],
            }
        ],
    }
    work = tmp_path / "work"
    work.mkdir()
    report = evaluate(repo, dataset, work)
    summary = report.summary()
    assert summary["detected"] == 1 and summary["defects"] == 2
    assert summary["profile_facts_found"] == ["lib/model/Event.dart: Event.year: int?"]
    assert [d["detected_by"] for d in summary["per_defect"]] == [["diff_hygiene"], []]
