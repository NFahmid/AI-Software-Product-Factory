"""The Reviewer judges against the repository: project context, full files, repaired references."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from gtaf_factory.agents.common.project_context import ProjectContext
from gtaf_factory.agents.reviewer.context import ChangedFileText
from gtaf_factory.agents.reviewer.render import render_review_input
from gtaf_factory.agents.reviewer.validator import check_review_consistency, repair_references
from gtaf_factory.integrations.gitlab.models import DiffResult, DiffStatus, FileDiff
from gtaf_factory.orchestrator.review.gitlab_diff import (
    FULL_FILE_MAX_CHARS,
    FULL_FILES_BUDGET_CHARS,
    read_changed_files,
)
from gtaf_factory.prompts.reviewer import CURRENT_PROMPT_VERSION, render_system_prompt
from tests.review.support import findings, issue, met, not_met, pure_context

PROJECT = ProjectContext(
    agent="reviewer",
    profile_id="feedfacecafebeef",
    project_path="team/app",
    commit_sha="b" * 40,
    data={
        "summary": "A reading tracker.",
        "domain_model": [{"name": "ReadingSession", "identifier": "id: int", "evidence_paths": []}],
        "non_goals": ["no concurrent access to the data file"],
    },
)


def test_the_request_carries_the_project_context_and_full_files_as_data() -> None:
    context = pure_context(
        project_context=PROJECT,
        full_files=(ChangedFileText("app.py", "def reschedule(): ...\n"),),
    )

    text = render_review_input(context).text

    assert "## 7. Project context" in text and "identifier id: int" in text
    assert "no concurrent access to the data file" in text
    assert "## 8. Full text of the changed files" in text and "def reschedule()" in text
    assert '<untrusted_data kind="project_context"' in text
    assert '<untrusted_data kind="file"' in text
    assert context.manifest.to_dict()["project_context"]["profile_id"] == PROJECT.profile_id


def _contract(prompt: str) -> str:
    """The output rules without the example JSON."""
    rules = prompt.split("# Output format")[1]
    return rules[: rules.rindex("\n{\n")] + rules[rules.rindex("\n}") :]


def test_the_v4_prompt_puts_the_repository_above_the_design_and_sets_a_blocking_bar() -> None:
    prompt = render_system_prompt()

    assert CURRENT_PROMPT_VERSION == "reviewer-v11"
    assert "# Order of authority" in prompt
    assert "The blocking bar" in prompt and "never blocking" in prompt
    assert "must be in a file the correction changed" in prompt
    assert "RESOLVED - not a defect" in prompt
    # the strict output contract is untouched (the example's own values follow v11's rules)
    assert _contract(render_system_prompt("reviewer-v3")) == _contract(prompt)


def test_wrong_references_that_decide_nothing_are_dropped_not_retried() -> None:
    context = pure_context()
    raw: dict[str, Any] = findings(
        "changes_required",
        criteria_results=[
            {**met(1), "evidence_refs": ["app.py:3", "ghost.py"]},
            met(2),
            {**not_met(3), "evidence_refs": ["somewhere/else.py:9"]},
        ],
        blocking_issues=[issue("B1", location="ghost.py:4")],
    )

    repaired = repair_references(raw, context)

    assert repaired["criteria_results"][0]["evidence_refs"] == ["app.py:3"]
    assert repaired["criteria_results"][2]["evidence_refs"] == []
    assert repaired["blocking_issues"][0]["location"] is None
    assert check_review_consistency(repaired, context) == []
    assert raw["blocking_issues"][0]["location"] == "ghost.py:4"  # the input is not modified


def test_a_met_verdict_without_any_real_evidence_still_goes_back() -> None:
    context = pure_context()
    raw = findings(criteria_results=[{**met(1), "evidence_refs": ["ghost.py"]}, met(2), met(3)])

    repaired = repair_references(raw, context)

    assert [v.code.value for v in check_review_consistency(repaired, context)] == [
        "unknown_reference"
    ]


def test_full_files_are_read_after_the_change_within_budget_and_without_secrets(
    tmp_path: Path,
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "app.py").write_text(
        "token = 'glpat-" + "never-shown-0123456789'\n", encoding="utf-8"
    )
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (tmp_path / "big.py").write_text("x = 1\n" * 10_000, encoding="utf-8")
    diff = DiffResult(
        base_sha="a" * 40,
        head_sha="b" * 40,
        files=[
            FileDiff(path="app.py", status=DiffStatus.MODIFIED),
            FileDiff(path=".env", status=DiffStatus.MODIFIED),
            FileDiff(path="big.py", status=DiffStatus.ADDED),
            FileDiff(path="gone.py", status=DiffStatus.DELETED),
        ],
        files_changed=4,
        total_additions=0,
        total_deletions=0,
        truncated=False,
        max_bytes=1000,
    )

    files = {f.path: f for f in read_changed_files(tmp_path, diff)}

    assert set(files) == {"app.py", "big.py"}
    assert "glpat-" + "never-shown" not in files["app.py"].text
    assert files["big.py"].truncated and len(files["big.py"].text) <= FULL_FILE_MAX_CHARS


def test_a_file_the_diff_cut_short_gets_its_full_text_before_the_small_ones(
    tmp_path: Path,
) -> None:
    """The full text is the Reviewer's only view of a file whose patch was cut: it goes first."""
    small = {f"s{i}.js": "y" * 9_000 for i in range(12)}  # 108k: more than the whole budget
    for name, text in small.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    (tmp_path / "theme.test.mjs").write_text("t" * 16_000, encoding="utf-8")
    diff = DiffResult(
        base_sha="a" * 40,
        head_sha="b" * 40,
        files=[FileDiff(path=n, status=DiffStatus.ADDED) for n in small]
        + [FileDiff(path="theme.test.mjs", status=DiffStatus.ADDED, patch_truncated=True)],
        files_changed=len(small) + 1,
        total_additions=0,
        total_deletions=0,
        truncated=True,
        max_bytes=1000,
    )

    files = {f.path: f for f in read_changed_files(tmp_path, diff)}

    assert "theme.test.mjs" in files and not files["theme.test.mjs"].truncated
    assert sum(len(f.text) for f in files.values()) <= FULL_FILES_BUDGET_CHARS
