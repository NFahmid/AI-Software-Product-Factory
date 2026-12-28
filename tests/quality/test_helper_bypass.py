"""The shared request helper, the files that skip it, and the check that reports them."""

from __future__ import annotations

from pathlib import Path

from gtaf_factory.agents.repo_profile.grounding import helper_invariants
from gtaf_factory.agents.repo_profile.helpers import find_bypasses, find_wrappers
from gtaf_factory.validation_engine.checks.gates import GateMode
from gtaf_factory.validation_engine.checks.helper_bypass import (
    RULE_ADDED,
    RULE_STORY,
    analyse,
    helper_bypass_check,
    is_session_story,
)
from tests.quality.support import AUTH_TS, BYPASS_TS, client, commit, project

TEXTS = {
    "src/api/auth.ts": AUTH_TS,
    "src/api/rubrics.ts": client("rubrics"),
    "src/api/school.ts": client("school"),
    "src/api/whiteboardService.ts": BYPASS_TS,
}

ADDS_FETCH = """\
import { getAccessToken } from "@/api/auth";
export async function loadNotes() {
  const token = getAccessToken();
  return fetch("/api/notes/", { headers: { Authorization: `Bearer ${token}` } });
}
"""


def test_the_helper_that_renews_the_session_is_found_with_its_uses() -> None:
    wrappers = find_wrappers(TEXTS)

    assert [w.name for w in wrappers] == ["authenticatedFetch"]
    helper = wrappers[0]
    assert helper.path == "src/api/auth.ts" and helper.renews and helper.uses == 8


def test_a_file_with_its_own_authorisation_that_never_calls_the_helper_is_a_bypass() -> None:
    bypasses = find_bypasses(TEXTS, find_wrappers(TEXTS))

    assert [(b.path, b.calls) for b in bypasses] == [("src/api/whiteboardService.ts", 2)]


def test_the_helper_file_itself_and_clients_that_use_it_are_not_bypasses() -> None:
    paths = {b.path for b in find_bypasses(TEXTS, find_wrappers(TEXTS))}

    assert "src/api/auth.ts" not in paths and "src/api/rubrics.ts" not in paths


def test_a_project_without_a_helper_has_no_bypass() -> None:
    texts = {"src/a.ts": BYPASS_TS, "src/b.ts": 'export const x = () => fetch("/api/x");\n'}

    assert find_wrappers(texts) == []
    assert find_bypasses(texts, []) == []


def test_tests_and_dependencies_are_not_looked_at() -> None:
    texts = {**TEXTS, "node_modules/x/index.js": BYPASS_TS, "src/api/a.test.ts": BYPASS_TS}

    assert [b.path for b in find_bypasses(texts, find_wrappers(texts))] == [
        "src/api/whiteboardService.ts"
    ]


def test_the_profile_states_the_helper_and_names_the_files_that_skip_it(tmp_path: Path) -> None:
    repo, _ = project(tmp_path)
    names = [
        "frontend/src/api/auth.ts",
        "frontend/src/api/rubrics.ts",
        "frontend/src/api/school.ts",
        "frontend/src/api/whiteboardService.ts",
    ]

    (fact,) = helper_invariants(repo, names)

    assert fact.id == "inv:helper:authenticatedFetch" and fact.kind == "helper"
    assert "renews it on a 401" in fact.statement
    assert "frontend/src/api/whiteboardService.ts (2 calls)" in fact.statement
    assert "never renew the session" in fact.statement
    assert fact.examples == ["frontend/src/api/whiteboardService.ts:4"]


def test_a_helper_used_in_fewer_than_three_places_is_not_a_convention(tmp_path: Path) -> None:
    texts = {"src/api/auth.ts": AUTH_TS, "src/api/a.ts": client("a")[:200]}
    for name, text in texts.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")

    assert helper_invariants(tmp_path, list(texts)) == []


# ----- the CI check --------------------------------------------------------------------------


def test_a_change_that_adds_its_own_authorised_fetch_is_reported(tmp_path: Path) -> None:
    repo, base = project(tmp_path)
    commit(repo, {"frontend/src/api/notes.ts": ADDS_FETCH})

    findings = analyse(repo, base)

    added = [f for f in findings if f.rule == RULE_ADDED]
    assert [(f.path, f.line) for f in added] == [("frontend/src/api/notes.ts", 4)]
    assert "authenticatedFetch" in added[0].message and "renews the session" in added[0].message
    assert added[0].fix == "call authenticatedFetch(...) instead of fetch(...)"
    assert not any(f.rule == RULE_STORY for f in findings)  # no story text: nothing about it


def test_a_change_that_uses_the_helper_adds_nothing(tmp_path: Path) -> None:
    repo, base = project(tmp_path)
    commit(repo, {"frontend/src/api/notes.ts": client("notes")})

    assert analyse(repo, base) == []


def test_a_story_about_the_session_names_the_file_still_going_around_the_helper(
    tmp_path: Path,
) -> None:
    repo, base = project(tmp_path)
    commit(repo, {"frontend/src/hooks/useTokenRefresh.ts": "export const x = 1;\n"})

    findings = analyse(
        repo, base, story_text="Automatically renew the session on the whiteboard page"
    )

    (story,) = [f for f in findings if f.rule == RULE_STORY]
    assert story.path == "frontend/src/api/whiteboardService.ts"
    assert "still calls fetch() 2 time(s)" in story.message
    assert "renew an expired token" in story.message
    assert "instead of adding a second mechanism" in story.fix


def test_a_story_that_is_not_about_the_session_gets_no_such_finding(tmp_path: Path) -> None:
    repo, base = project(tmp_path)
    commit(repo, {"frontend/src/ui/x.ts": "export const x = 1;\n"})

    assert analyse(repo, base, story_text="Show the estimated reading time") == []


def test_the_story_finding_is_not_repeated_for_a_file_already_reported(tmp_path: Path) -> None:
    repo, base = project(tmp_path)
    commit(repo, {"frontend/src/api/whiteboardService.ts": BYPASS_TS + ADDS_FETCH})

    findings = analyse(repo, base, story_text="renew the token")

    rules = [(f.rule, f.path) for f in findings]
    assert rules.count((RULE_ADDED, "frontend/src/api/whiteboardService.ts")) == 1
    assert (RULE_STORY, "frontend/src/api/whiteboardService.ts") not in rules


def test_session_words_are_recognised() -> None:
    assert is_session_story("After 15 minutes my session stops working")
    assert not is_session_story("When I am logged out I can still open the data")
    assert not is_session_story("Only a logged-in teacher who owns it may delete it")
    assert is_session_story("The token expires after 15 minutes")
    assert not is_session_story("Show the estimated reading time")


def test_the_host_check_reports_in_the_requested_mode(tmp_path: Path) -> None:
    repo, base = project(tmp_path)
    commit(repo, {"frontend/src/api/notes.ts": ADDS_FETCH})

    advisory = helper_bypass_check(base_branch=None, base_candidates=[base], mode=GateMode.ADVISORY)
    blocking = helper_bypass_check(base_branch=None, base_candidates=[base], mode=GateMode.BLOCKING)

    assert advisory is not None and blocking is not None
    result, findings = advisory(repo)
    assert result.name == "helper-bypass" and not result.required
    assert result.status.value == "failed" and "advisory" in (result.failure_reason or "")
    assert findings[0]["rule"] == RULE_ADDED
    required, blocked = blocking(repo)
    assert required.required and blocked[0]["blocking"] is True


def test_the_host_check_is_off_when_the_gate_is_off_and_silent_when_all_is_well(
    tmp_path: Path,
) -> None:
    repo, base = project(tmp_path)
    commit(repo, {"frontend/src/api/notes.ts": client("notes")})

    assert helper_bypass_check(base_branch=None, base_candidates=[base], mode=GateMode.OFF) is None
    check = helper_bypass_check(base_branch=None, base_candidates=[base], mode=GateMode.ADVISORY)
    assert check is not None and check(repo) is None


def test_the_check_is_skipped_when_the_base_commit_is_missing(tmp_path: Path) -> None:
    repo, _ = project(tmp_path)

    check = helper_bypass_check(
        base_branch=None, base_candidates=["0" * 40], mode=GateMode.ADVISORY
    )
    assert check is not None
    result, findings = check(repo)

    assert result.status.value == "skipped" and findings == []


PARTIAL_TS = """\
import { authenticatedFetch, getAccessToken } from "@/api/auth";
export async function saveState(id: string) {
  return authenticatedFetch(`/api/whiteboard/${id}/states/`, { method: "POST" });
}
export async function getSession(id: string) {
  const token = getAccessToken();
  return fetch(`/api/whiteboard/${id}/`, { headers: { Authorization: `Bearer ${token}` } });
}
export async function getHeaders() {
  return fetch("/api/public/config/");
}
"""


def test_a_file_that_moves_some_calls_to_the_helper_and_leaves_others_is_a_partial_bypass() -> None:
    texts = {**TEXTS, "src/api/whiteboardService.ts": PARTIAL_TS}
    wrappers = find_wrappers(texts)

    assert find_bypasses(texts, wrappers) == []  # the strict reading: it does call the helper
    partial = find_bypasses(texts, wrappers, partial=True)

    assert [(b.path, b.calls, b.partial) for b in partial] == [
        ("src/api/whiteboardService.ts", 1, True)
    ]  # the call with its own token; the plain public fetch is not counted


def test_a_session_story_reports_the_calls_that_still_go_around_the_helper(tmp_path: Path) -> None:
    repo, base = project(tmp_path)
    old_call = (
        "const response = await fetch(`/api/whiteboard/${id}/`, {"
        + chr(10)
        + "    headers: { Authorization: `Bearer ${token}` },"
        + chr(10)
        + "  });"
    )
    assert old_call in BYPASS_TS
    fixed_one = BYPASS_TS.replace(
        old_call, "const response = await authenticatedFetch(`/api/whiteboard/${id}/`);"
    ).replace(
        'import { getAccessToken } from "@/api/auth";',
        'import { authenticatedFetch, getAccessToken } from "@/api/auth";',
    )
    commit(repo, {"frontend/src/api/whiteboardService.ts": fixed_one})

    findings = analyse(repo, base, story_text="the whiteboard must renew the session")

    story = [f for f in findings if f.rule == RULE_STORY]
    assert [f.path for f in story] == ["frontend/src/api/whiteboardService.ts"]
    assert "beside calls of authenticatedFetch" in story[0].message
