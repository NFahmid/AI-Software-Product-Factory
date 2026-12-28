"""The Reviewer's context: only the allowed inputs, an explicit truncation marker, a manifest."""

from __future__ import annotations

import dataclasses
import json

from gtaf_factory.agents.reviewer import (
    CiInput,
    DiffFileInput,
    DiffInput,
    ReviewContext,
    build_diff_section,
    render_review_input,
    summarize_problem,
)
from gtaf_factory.agents.reviewer.context import EXCLUDED_INPUTS, MIN_USEFUL_PATCH_BYTES
from gtaf_factory.agents.reviewer.render import COMPLETE_MARKER, TRUNCATION_MARKER
from tests.review.support import BASE_SHA, CRITERIA, ENGINEER_CLAIMS, HEAD_SHA, pure_context


def patch(label: str, lines: int, width: int = 49) -> str:
    return "".join(f"+{label} {i:04d} " + "x" * (width - 12) + "\n" for i in range(lines))


def diff_of(*files: DiffFileInput, **kw) -> DiffInput:
    return DiffInput(BASE_SHA, HEAD_SHA, list(files), **kw)


# ----- what goes in -----------------------------------------------------------------------------


def test_the_context_has_exactly_the_allowed_parts() -> None:
    names = {f.name for f in dataclasses.fields(ReviewContext)}

    assert names == {
        "workflow_id",
        "iteration",
        "review_id",
        "engineering_run_id",
        "problem",
        "story",
        "acceptance_criteria",
        "design",
        "diff",
        "ci",
        "manifest",
        "previous_review_id",
        "previous_issues",
        "project_context",
        "full_files",
        "correction_files",
        "reference_files",
        "risk_notes",
        "attachments",  # the files the person attached: part of the request
    }


def test_the_rendered_input_contains_story_design_diff_ci_and_iteration() -> None:
    context = pure_context(iteration=2)
    text = render_review_input(context).text

    for number, criterion in enumerate(CRITERIA, start=1):
        assert f"AC{number}: {criterion}" in text
    assert "iteration: 2" in text
    assert json.dumps(context.design["feature_overview"]) in text
    assert "CI PASSED: all 2 required checks passed" in text
    assert "+x" in text  # the patch
    assert "Readers lose progress" in text  # the problem summary
    # the model is not asked to echo identifiers: they are added by the orchestration layer
    assert context.review_id not in text and context.engineering_run_id not in text
    # reference ids are noise: only the story's own fields are shown
    assert "source_opportunity_ids" not in text


def test_the_engineering_agents_own_claims_are_not_part_of_the_context() -> None:
    """The context builder has no input for them; the assembler never reads them (see the
    service tests for the persisted run that carries them)."""
    text = render_review_input(pure_context()).text

    for claim in ENGINEER_CLAIMS.values():
        assert claim not in text
    assert set(EXCLUDED_INPUTS) >= {"engineering_agent_self_assessment", "commit_message_claims"}


def test_the_rendering_is_deterministic() -> None:
    context = pure_context()

    first, second = render_review_input(context), render_review_input(context)

    assert first == second and len(first.sha256) == 64


def test_secret_looking_text_in_the_diff_is_redacted() -> None:
    leaked = "+TOKEN = 'glpat-AbCdEf0123456789xyz'\n"
    context = pure_context(
        diff=diff_of(DiffFileInput("settings.py", "modified", 1, 0, patch=leaked))
    )

    text = render_review_input(context).text

    assert "glpat-AbCdEf0123456789xyz" not in text
    assert "[REDACTED]" in text


def test_problem_summary_is_short_single_line_and_marked_when_cut() -> None:
    summary = summarize_problem("word " * 500)

    assert len(summary) <= 400 and "\n" not in summary and summary.endswith("…")
    assert summarize_problem("  a\n b  ") == "a b"


# ----- the diff budget -------------------------------------------------------------------------


def test_a_complete_diff_is_marked_complete() -> None:
    text = render_review_input(pure_context()).text

    assert COMPLETE_MARKER in text and TRUNCATION_MARKER not in text


def test_a_diff_over_budget_is_marked_incomplete_with_the_omitted_files_listed() -> None:
    files = [
        DiffFileInput("a.py", "modified", 10, 0, patch=patch("a", 6)),
        DiffFileInput("b.py", "modified", 10, 0, patch=patch("b", 6)),
        DiffFileInput("big.py", "modified", 99, 0, patch=patch("big", 200)),
    ]
    budget = len(files[0].patch) + len(files[1].patch)  # exactly a and b fit

    context = pure_context(diff=diff_of(*files), diff_budget_bytes=budget)
    text = render_review_input(context).text

    assert context.diff.truncated
    assert context.diff.omitted_files == ("big.py",)
    assert context.diff.changed_files == ("a.py", "b.py", "big.py")  # the full list survives
    assert TRUNCATION_MARKER in text and COMPLETE_MARKER not in text
    assert 'Files whose patch is omitted entirely: ["big.py"]' in text
    assert "[PATCH OMITTED" in text
    assert "NOT the full change" in text
    manifest = context.manifest.to_dict()["diff"]
    assert manifest["truncated"] is True and manifest["omitted_files"] == ["big.py"]
    assert manifest["budget_bytes"] == budget and manifest["files_changed"] == 3


def test_the_smallest_patches_are_kept_first_and_a_large_one_is_cut_at_a_line() -> None:
    small = DiffFileInput("small.py", "modified", 1, 0, patch=patch("s", 2))
    large = DiffFileInput("large.py", "modified", 50, 0, patch=patch("l", 100))
    budget = len(small.patch) + MIN_USEFUL_PATCH_BYTES + 20

    section = build_diff_section(diff_of(large, small), budget)

    by_path = {f.path: f for f in section.files}
    assert by_path["small.py"].patch == small.patch and not by_path["small.py"].patch_truncated
    cut = by_path["large.py"]
    assert cut.patch_truncated and cut.patch.endswith("\n")
    assert 0 < len(cut.patch) <= MIN_USEFUL_PATCH_BYTES + 20
    assert section.truncated_files == ("large.py",) and section.omitted_files == ()
    assert section.patch_bytes <= budget


def test_a_source_that_already_truncated_is_never_reported_as_complete() -> None:
    cut = DiffFileInput("x.py", "modified", 5, 0, patch="", patch_truncated=True)
    section = build_diff_section(
        diff_of(cut, truncated=True, omitted_files=["x.py"]), budget_bytes=10_000
    )

    assert section.truncated and section.omitted_files == ("x.py",)


def test_binary_and_empty_changes_are_neither_omitted_nor_hidden() -> None:
    files = [
        DiffFileInput("logo.png", "added", 0, 0, is_binary=True),
        DiffFileInput("mode.sh", "modified", 0, 0, patch=""),
    ]
    context = pure_context(diff=diff_of(*files))
    text = render_review_input(context).text

    assert not context.diff.truncated and context.diff.omitted_files == ()
    assert "logo.png" in text and "binary, no patch shown" in text
    assert "[no textual patch" in text


def test_the_manifest_records_which_artefact_versions_went_in() -> None:
    context = pure_context(iteration=3)
    manifest = context.manifest.to_dict()

    roles = {a["role"]: a for a in manifest["artefacts"]}
    assert set(roles) == {"problem", "story", "design", "engineering_run", "ci_result"}
    assert roles["story"]["version"] == 2 and roles["story"]["content_hash"] == "h-story"
    assert roles["ci_result"]["artefact_id"] == context.ci.artefact_id
    assert manifest["iteration"] == 3 and manifest["schema"] == "review-context/1"
    assert manifest["ci"] == {
        "artefact_id": context.ci.artefact_id,
        "version": 1,
        "iteration": 1,
        "status": "passed",
    }
    assert manifest["diff"]["base_sha"] == BASE_SHA and manifest["diff"]["head_sha"] == HEAD_SHA
    assert manifest["excluded"] == list(EXCLUDED_INPUTS)
    json.dumps(manifest)  # JSON-ready, so it can go in an audit event


def test_a_failed_ci_summary_is_carried_with_its_check_names() -> None:
    ci = CiInput(
        artefact_id="c1",
        version=2,
        iteration=1,
        status="failed",
        passed=False,
        headline="CI FAILED: 1 of 2 required checks did not pass (test)",
        text="- test [test] failed\n  exit code: 1\n  stderr (tail):\n    boom",
        failed_required=("test",),
    )
    text = render_review_input(pure_context(ci=ci)).text

    assert "CI status: FAILED" in text and "exit code: 1" in text and "boom" in text
