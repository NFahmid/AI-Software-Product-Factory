"""A file the investigator saw only in part cannot show that something is missing from it."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest

from gtaf_factory.agents.investigator import InvestigatorAgent
from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager
from gtaf_factory.orchestrator.investigation import InvestigationService
from gtaf_factory.orchestrator.investigation.absence import (
    HELD,
    claims_absence,
    hold_back_absences,
)
from gtaf_factory.orchestrator.investigation.select import (
    PER_FILE_CHARS,
    TOTAL_CHARS,
    Chosen,
    Coverage,
    build_excerpts,
    excerpt,
    line_ranges,
)
from gtaf_factory.prompts.investigator import CURRENT_PROMPT_VERSION, render_system_prompt
from gtaf_factory.schemas.investigation import Investigation
from tests.fakes.llm_provider import FakeLLMProvider
from tests.investigation.test_investigation import FakeGitLab, Steps, write

PAGE = "app/orders/view.py"
CALL_LINE = 60


def long_page(lines: int = 400) -> str:
    """An import at the top, its call below the top window, and the story's words far from both."""
    rows = [f"value_{i} = {i}  # filler filler filler" for i in range(1, lines + 1)]
    rows[13] = "from app.audit import record_audit"
    for index in range(28, 32):
        rows[index] = "order order order invoice"
    rows[CALL_LINE - 1] = "record_audit(current)"
    for index in range(lines - 30, lines - 25):
        rows[index] = "order order invoice invoice"
    return "\n".join(rows) + "\n"


def excerpts_of(root: Path, files: dict[str, str], total: int = TOTAL_CHARS) -> Any:
    write(root, files)
    return build_excerpts(
        root, [Chosen(name, 1, "test") for name in files], ["order", "invoice"], total=total
    )


# ----- what is shown ------------------------------------------------------------------------


def test_a_file_cut_to_its_share_is_shown_whole_when_the_total_has_room(tmp_path: Path) -> None:
    text = long_page()
    assert len(text) > PER_FILE_CHARS

    shown = excerpts_of(tmp_path, {PAGE: text})

    assert shown.coverage[PAGE] == Coverage(400)
    assert f"L{CALL_LINE}: record_audit(current)" in shown.text
    assert "[COMPLETE: all 400 lines are shown]" in shown.text
    assert "not shown" not in shown.text


def test_a_file_that_cannot_be_shown_whole_names_every_line_left_out(tmp_path: Path) -> None:
    shown = excerpts_of(tmp_path, {PAGE: long_page()}, total=9_000)

    seen = shown.coverage[PAGE]
    assert not seen.complete and CALL_LINE in seen.unread
    assert "record_audit(current)" not in shown.text
    assert "[PARTIAL: of 400 lines these are NOT shown" in shown.text
    assert line_ranges(seen.unread) in shown.text
    printed = {
        int(line[1 : line.index(":")]) for line in shown.text.splitlines() if line[:1] == "L"
    }
    assert printed.isdisjoint(seen.unread)
    assert printed | set(seen.unread) == set(range(1, 401))


def test_the_spare_room_goes_to_the_most_related_cut_file_first(tmp_path: Path) -> None:
    files = {"src/first.py": long_page(), "src/second.py": long_page()}

    shown = excerpts_of(tmp_path, files, total=26_000)

    assert shown.coverage["src/first.py"].complete
    assert not shown.coverage["src/second.py"].complete
    assert len(shown.text) <= 26_000


def test_the_gaps_say_which_lines_they_hide_also_at_the_end_of_the_file() -> None:
    text = "\n".join(f"line {i}" for i in range(1, 600))

    shown = excerpt(text, [], budget=2500)

    assert shown.startswith("L1: line 1\n")  # nothing is left out before the first line
    assert shown.endswith("... (lines 13-599 not shown)")


def test_a_budget_that_ends_inside_the_windows_reports_the_rest_as_unseen() -> None:
    text = long_page()

    shown = excerpt(text, ["order"], budget=600)

    assert shown.splitlines()[-1].endswith("-400 not shown)")


def test_a_line_shown_only_in_part_counts_as_not_seen(tmp_path: Path) -> None:
    long_line = "x = '" + "a" * (PER_FILE_CHARS + 1_000) + "'; record_audit()"
    filler = "\n".join("y = 1" for _ in range(20))

    whole = excerpts_of(tmp_path / "a", {PAGE: f"{filler}\n{long_line}\n"})
    cut = excerpts_of(tmp_path / "b", {PAGE: f"{filler}\n{long_line}\n"}, total=5_000)

    assert whole.coverage[PAGE].complete and "record_audit()" in whole.text
    assert cut.coverage[PAGE].unread == (21,)
    assert "(rest of line not shown)" in cut.text and "record_audit()" not in cut.text


def test_many_unseen_ranges_are_summed_up() -> None:
    assert line_ranges([3, 4, 5, 9]) == "3-5, 9"
    assert line_ranges(list(range(1, 60, 2))).endswith("(+18 more)")


# ----- what may be claimed ------------------------------------------------------------------


@pytest.mark.parametrize(
    "claim",
    [
        "The page does not call record_audit",
        "The view doesn't check the owner",
        "The view doesn’t check the owner",
        "No permission class",
        "Saves without validating",
        "The id is ignored",
        "The redirect discards the query",
        "Audit logging is missing",
        "The handler lacks a guard",
        "The hook is never called",
        "The import is unused",
        "It fails to keep the filter",
    ],
)
def test_wording_that_says_something_is_missing_is_recognised(claim: str) -> None:
    assert claims_absence(claim)


@pytest.mark.parametrize(
    "claim",
    [
        "The page calls record_audit",
        "Another view shares the serializer",
        "Notes are saved to the database",
        "Handles the drag and drop of files",
    ],
)
def test_ordinary_findings_are_not_taken_for_claims_of_absence(claim: str) -> None:
    assert not claims_absence(claim)


def report_about(path: str) -> dict[str, Any]:
    return {
        "summary": "Orders are shown by one view. The view does not record an audit entry.",
        "current_behaviour": [
            {"what": "The view does not call record_audit", "where": f"{path}:14"},
            {"what": "The view shows the order", "where": f"{path}:30"},
        ],
        "entry_points": [
            {
                "name": "GET /orders/<id>/",
                "where": f"{path}:30",
                "today": "shows an order; no audit entry",
                "relevance": "must_change",
            }
        ],
        "existing_mechanisms": [
            {"name": "record_audit", "where": f"{path}:14", "use_for": "never used here yet"}
        ],
        "siblings_and_callers": [
            {"what": "The export is not audited either", "where": f"{path}:30", "risk": "gap"}
        ],
        "open_points": ["Is the export audited?"],
    }


def test_claims_of_absence_about_a_partly_seen_file_are_held_back(tmp_path: Path) -> None:
    shown = excerpts_of(tmp_path, {PAGE: long_page()}, total=9_000)

    checked, held = hold_back_absences(
        Investigation.model_validate(report_about(PAGE)), shown.coverage, tmp_path
    )

    assert checked.summary == "Orders are shown by one view."
    assert [b.what for b in checked.current_behaviour] == ["The view shows the order"]
    assert checked.siblings_and_callers == []
    # the route and the helper stay known, without the unproven description
    assert checked.entry_points[0].name == "GET /orders/<id>/"
    assert checked.entry_points[0].relevance == "must_change"
    assert checked.entry_points[0].today == HELD
    assert checked.existing_mechanisms[0].use_for == HELD
    assert checked.open_points == ["Is the export audited?"]
    assert len(held) == 5
    call = next(h for h in held if h.startswith("The view does not call record_audit"))
    assert f"{PAGE} was read only in part (not shown:" in call
    assert f"`record_audit` is in {PAGE} at line(s) {CALL_LINE}" in call


def test_the_same_claims_about_a_wholly_seen_file_stand(tmp_path: Path) -> None:
    shown = excerpts_of(tmp_path, {PAGE: long_page()})
    report = Investigation.model_validate(report_about(PAGE))

    checked, held = hold_back_absences(report, shown.coverage, tmp_path)

    assert held == [] and checked == report


def test_only_the_files_a_claim_is_about_decide(tmp_path: Path) -> None:
    shown = excerpts_of(
        tmp_path, {"a/small.py": "x = 1\n", "a/big.py": long_page(), "b/other.py": "y = 2\n"}, 9_000
    )
    assert [p for p, c in shown.coverage.items() if not c.complete] == ["a/big.py"]
    write(tmp_path, {"a/unread.py": "def check_owner(): ...\n"})
    report = Investigation.model_validate(
        {
            "current_behaviour": [
                {"what": "small has no guard", "where": "a/small.py:1"},
                {"what": "a/big.py has no guard, unlike this one", "where": "a/small.py:1"},
                {"what": "Nothing calls check_owner", "where": "a/unread.py:1"},
                {"what": "There is no owner check", "where": ""},
            ]
        }
    )

    checked, held = hold_back_absences(report, shown.coverage, tmp_path)

    assert [b.what for b in checked.current_behaviour] == ["small has no guard"]
    assert "a/big.py was read only in part" in held[0]
    assert "a/unread.py was not read" in held[1]
    assert "`check_owner` is in a/unread.py at line(s) 1" in held[1]
    assert "1 file(s) were read only in part" in held[2]


# ----- the service --------------------------------------------------------------------------

STORY = {
    "title": "Audit order views",
    "i_want": "every order view to record who looked",
    "so_that": "invoices can be traced",
    "acceptance_criteria": [],
}


def run_service(tmp_path: Path, source: dict[str, str]) -> tuple[Any, FakeLLMProvider, Steps]:
    write(tmp_path / "source", source)
    llm = FakeLLMProvider(responses=[json.dumps(report_about(PAGE))])
    steps = Steps()
    built = InvestigationService(
        FakeGitLab(tmp_path / "source"),
        WorkspaceManager(tmp_path / "workspaces"),
        InvestigatorAgent(llm),
        progress=steps,  # type: ignore[arg-type]
        file_lister=lambda root: sorted(source),
    )
    return built.investigate(uuid.uuid4(), STORY), llm, steps


def test_the_report_the_design_gets_does_not_state_what_was_not_seen(tmp_path: Path) -> None:
    huge = long_page(2_500)
    assert TOTAL_CHARS < len(huge) < 200_000

    result, llm, steps = run_service(tmp_path, {PAGE: huge})

    assert "[PARTIAL: of 2500 lines" in llm.calls[0][1].content
    assert result.partial_files == (PAGE,) and result.unconfirmed == 5
    assert result.run_metadata()["partial_files"] == [PAGE]
    assert result.run_metadata()["unconfirmed_claims"] == 5
    facts, rest = result.text.split("Not settled by the code: said to be missing", 1)
    warnings = rest.split("\n\n", 1)[0]
    assert "Read only in part" in facts and "The view shows the order" in facts
    for claim in ("does not call", "does not record", "no audit entry", "not audited either"):
        assert claim not in facts and claim in warnings
    assert f"`record_audit` is in {PAGE} at line(s) {CALL_LINE}" in warnings
    assert any("unconfirmed" in c[2] for c in steps.calls if c[0] == "end")


def test_a_report_on_wholly_read_files_is_passed_on_unchanged(tmp_path: Path) -> None:
    result, llm, _ = run_service(tmp_path, {PAGE: long_page()})

    assert f"L{CALL_LINE}: record_audit(current)" in llm.calls[0][1].content
    assert result.partial_files == () and result.unconfirmed == 0
    assert "NOT facts" not in result.text and "Read only in part" not in result.text
    assert "The view does not call record_audit" in result.text


# ----- the prompt ---------------------------------------------------------------------------


def test_the_current_prompt_says_a_gap_is_not_proof_and_the_old_one_is_kept() -> None:
    assert CURRENT_PROMPT_VERSION == "investigator-v2"
    current = render_system_prompt()
    assert "[PARTIAL: ...]" in current
    assert "Not seeing something is not proof that it is missing" in current
    assert "[PARTIAL" not in render_system_prompt("investigator-v1")
