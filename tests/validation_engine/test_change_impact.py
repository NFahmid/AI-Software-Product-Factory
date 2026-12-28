"""The caller-impact and repeated-logic host checks, on real git repositories.

The two cases that started them are in here as fixtures: a ``ReadingView`` rewrite that took
Previous/Next away from every screen but the one the story named, and a year converter that added
BH by subtraction next to AH computed with a 1.03 factor.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from gtaf_factory.factory_common.ui_check.changes import collect_changes
from gtaf_factory.schemas.ci_result import CheckStatus
from gtaf_factory.validation_engine.checks.change_impact import (
    RULE_CALLERS,
    RULE_LITERAL,
    RULE_SCALING,
    analyse_callers,
    analyse_duplicates,
    changed_existing_classes,
    duplicate_logic_check,
    impact_coverage_check,
)
from gtaf_factory.validation_engine.checks.gates import GateMode, load_gate_mode


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "core.autocrlf", "false")
    _write(repo, files)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


def _write(repo: Path, files: dict[str, str]) -> None:
    for path, text in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")


def _change(repo: Path, files: dict[str, str]) -> None:
    _write(repo, files)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")


READING_VIEW = """\
class ReadingView extends StatefulWidget {
  Widget build(BuildContext context) {
    return Scaffold(body: Text('event'));
  }
}
"""
EVENT_PAGE = """\
class EventPage extends StatelessWidget {
  Widget build(BuildContext context) => ReadingView(event: e);
}
"""
TIMELINE_PAGE = """\
class TimelinePage extends StatelessWidget {
  Widget build(BuildContext context) => ReadingView(event: e);
}
"""
SEARCH_PAGE = """\
class SearchPage extends StatelessWidget {
  Widget build(BuildContext context) => ReadingView(event: e, highlight: h);
}
"""
BASE_FILES = {
    "lib/widget/ReadingView.dart": READING_VIEW,
    "lib/pages/EventPage.dart": EVENT_PAGE,
    "lib/pages/TimelinePage.dart": TIMELINE_PAGE,
    "lib/pages/SearchPage.dart": SEARCH_PAGE,
}
REWRITTEN = READING_VIEW.replace("Text('event')", "Column(children: [Text('event'), NextBar()])")


# -- IM-01 -------------------------------------------------------------------------------------


def test_the_classes_a_change_touched_are_the_ones_that_existed(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, BASE_FILES)
    _change(
        repo,
        {
            "lib/widget/ReadingView.dart": REWRITTEN
            + "class NewHelper extends StatelessWidget {}\n",
        },
    )
    files = collect_changes(repo, base, include_worktree=False)
    assert changed_existing_classes(files) == {"ReadingView": "lib/widget/ReadingView.dart"}


def test_users_of_a_changed_class_that_no_scenario_or_test_mentions_are_reported(
    tmp_path: Path,
) -> None:
    repo, base = _repo(tmp_path, BASE_FILES)
    _change(repo, {"lib/widget/ReadingView.dart": REWRITTEN})
    design = {
        "test_scenarios": [
            {"description": "EventPage shows the Next bar", "steps": ["open EventPage"]}
        ]
    }

    (finding,) = analyse_callers(repo, base, design)

    assert finding.rule == RULE_CALLERS and finding.path == "lib/widget/ReadingView.dart"
    assert "TimelinePage" in finding.message and "SearchPage" in finding.message
    assert "EventPage (" not in finding.message  # the scenario covers it
    assert "2 of them appear in no design scenario" in finding.message
    assert not finding.blocking


def test_a_changed_test_that_names_the_user_covers_it(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, BASE_FILES)
    _change(
        repo,
        {
            "lib/widget/ReadingView.dart": REWRITTEN,
            "test/timeline_test.dart": "testWidgets('TimelinePage keeps the bar', (t) async {});\n",
            "test/search_test.dart": "testWidgets('SearchPage keeps the bar', (t) async {});\n",
            "test/event_test.dart": "testWidgets('EventPage keeps the bar', (t) async {});\n",
        },
    )
    assert analyse_callers(repo, base, None) == []


def test_a_class_nobody_uses_or_that_is_new_has_nothing_to_report(tmp_path: Path) -> None:
    repo, base = _repo(
        tmp_path, {"lib/a.dart": "class Lonely extends StatelessWidget {\n  int x;\n}\n"}
    )
    _change(repo, {"lib/a.dart": "class Lonely extends StatelessWidget {\n  int x;\n  int y;\n}\n"})
    assert analyse_callers(repo, base, None) == []
    _change(repo, {"lib/b.dart": "class Fresh extends StatelessWidget {}\n"})
    assert analyse_callers(repo, base, None) == []


def test_the_impact_check_is_advisory_by_default_and_blocks_when_told_to(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, BASE_FILES)
    _change(repo, {"lib/widget/ReadingView.dart": REWRITTEN})

    advisory = impact_coverage_check(
        mode=GateMode.ADVISORY, design=None, base_branch=None, base_candidates=[base]
    )
    assert advisory is not None
    result, findings = advisory(repo)  # type: ignore[misc]
    assert result.status is CheckStatus.FAILED and result.required is False
    assert [f["rule"] for f in findings] == [RULE_CALLERS] and findings[0]["blocking"] is False

    blocking = impact_coverage_check(
        mode=GateMode.BLOCKING, design=None, base_branch=None, base_candidates=[base]
    )
    result, findings = blocking(repo)  # type: ignore[misc]
    assert result.required is True and findings[0]["blocking"] is True

    assert impact_coverage_check(mode=GateMode.OFF, design=None, base_branch=None) is None


def test_without_the_base_commit_the_check_is_skipped_not_failed(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path, BASE_FILES)
    check = impact_coverage_check(
        mode=GateMode.ADVISORY, design=None, base_branch=None, base_candidates=["0" * 40]
    )
    result, findings = check(repo)  # type: ignore[misc]
    assert result.status is CheckStatus.SKIPPED and findings == []


# -- DL-01 / DL-02 -------------------------------------------------------------------------------

DATE_UTIL = """\
const int commonEra = 622;

String dateConverter(int? year) {
  if (year == null) {
    return "";
  }
  if (year < 0) {
    return "${year.abs()} BCE";
  } else if (year <= commonEra) {
    return "$year CE";
  } else {
    return "$year CE | ${((year - commonEra) * 1.03).ceil()} AH";
  }
}
"""


def test_a_year_shown_by_plain_subtraction_beside_a_scaled_one_is_reported(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {"lib/util/DateUtil.dart": DATE_UTIL})
    changed = DATE_UTIL.replace(
        '    return "$year CE";\n', '    return "$year CE (${commonEra - year} BH)";\n'
    )
    _change(repo, {"lib/util/DateUtil.dart": changed})

    findings = analyse_duplicates(repo, base)

    scaling = [f for f in findings if f.rule == RULE_SCALING]
    assert len(scaling) == 1
    assert "commonEra" in scaling[0].message and "1.03" in scaling[0].message
    assert scaling[0].path == "lib/util/DateUtil.dart"
    assert "BH" in scaling[0].snippet


def test_a_new_line_that_uses_the_factor_too_is_not_reported_as_dropping_it(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {"lib/util/DateUtil.dart": DATE_UTIL})
    changed = DATE_UTIL.replace(
        '    return "$year CE";\n',
        '    return "$year CE (${((commonEra - year) * 1.03).ceil()} BH)";\n',
    )
    _change(repo, {"lib/util/DateUtil.dart": changed})
    rules = {f.rule for f in analyse_duplicates(repo, base)}
    assert RULE_SCALING not in rules
    assert RULE_LITERAL in rules  # but the factor is now written twice


def test_unrelated_added_code_and_test_files_are_left_alone(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {"lib/util/DateUtil.dart": DATE_UTIL})
    _change(
        repo,
        {
            "lib/other.dart": "double scale(double v) => v * 1.03;\n",  # another file: no neighbour
            "test/date_test.dart": "void main() { expect(convert(1), 1.03); }\n",
        },
    )
    assert analyse_duplicates(repo, base) == []


def test_the_duplicate_check_reports_through_the_host_check_shape(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {"lib/util/DateUtil.dart": DATE_UTIL})
    _change(
        repo,
        {
            "lib/util/DateUtil.dart": DATE_UTIL.replace(
                '    return "$year CE";\n', '    return "$year CE (${commonEra - year} BH)";\n'
            )
        },
    )
    check = duplicate_logic_check(mode=GateMode.ADVISORY, base_branch=None, base_candidates=[base])
    assert check is not None
    result, findings = check(repo)  # type: ignore[misc]
    assert result.name == "duplicate-logic" and result.status is CheckStatus.FAILED
    assert result.required is False and "advisory" in (result.failure_reason or "")
    assert {f["rule"] for f in findings} == {RULE_SCALING}
    assert duplicate_logic_check(mode=GateMode.OFF, base_branch=None) is None


def test_the_shipped_policy_starts_both_gates_advisory() -> None:
    assert load_gate_mode("impact_coverage") is GateMode.ADVISORY
    assert load_gate_mode("duplicate_logic") is GateMode.ADVISORY


# -- the refinements the real merge requests called for ------------------------------------------

STATEFUL_VIEW = """\
class ReadingView extends StatefulWidget {
  State<ReadingView> createState() => _ReadingViewState();
}
class _ReadingViewState extends State<ReadingView> {
  Widget build(BuildContext context) {
    return Scaffold(body: Text('event'));
  }
}
"""
STATEFUL_USER = """\
class SearchPage extends StatefulWidget {
  State<SearchPage> createState() => _SearchPageState();
}
class _SearchPageState extends State<SearchPage> {
  Widget build(BuildContext context) => ReadingView(event: e);
}
"""


def test_a_widgets_private_state_class_counts_as_the_widget_and_users_are_named_by_widget(
    tmp_path: Path,
) -> None:
    repo, base = _repo(
        tmp_path,
        {"lib/widget/ReadingView.dart": STATEFUL_VIEW, "lib/pages/SearchPage.dart": STATEFUL_USER},
    )
    _change(
        repo,
        {
            "lib/widget/ReadingView.dart": STATEFUL_VIEW.replace(
                "Text('event')", "Column(children: [])"
            )
        },
    )
    (finding,) = analyse_callers(repo, base, None)
    assert "ReadingView was changed and is used by 1 other class(es)" in finding.message
    assert "SearchPage (lib/pages/SearchPage.dart:4)" in finding.message


def test_a_class_that_only_gained_code_is_not_reported(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, BASE_FILES)
    _change(
        repo,
        {
            "lib/widget/ReadingView.dart": READING_VIEW.replace(
                "    return Scaffold(body: Text('event'));\n  }\n",
                "    return Scaffold(body: Text('event'));\n  }\n  void extra() {}\n",
            )
        },
    )
    assert analyse_callers(repo, base, None) == []


def test_a_comparison_is_not_a_scaling_dropped(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {"lib/util/DateUtil.dart": DATE_UTIL})
    changed = DATE_UTIL.replace("  if (year < 0) {", "  if (year <= 0 && year < commonEra) {")
    _change(repo, {"lib/util/DateUtil.dart": changed})
    assert [f for f in analyse_duplicates(repo, base) if f.rule == RULE_SCALING] == []
