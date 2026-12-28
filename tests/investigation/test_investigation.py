"""The investigation before Design: which files it reads, what it asks, how it is checked."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gtaf_factory.agents.investigator import InvestigatorAgent, parse_investigation
from gtaf_factory.agents.investigator.agent import InvestigationParseError
from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager
from gtaf_factory.orchestrator.investigation import (
    InvestigationService,
    render_investigation,
    verify,
)
from gtaf_factory.orchestrator.investigation.select import (
    Chosen,
    build_excerpts,
    choose_files,
    excerpt,
    path_of,
    terms_of,
)
from gtaf_factory.schemas.investigation import Investigation
from tests.fakes.llm_provider import FakeLLMProvider
from tests.quality.support import AUTH_TS, client

STORY = {
    "title": "Protect rubric endpoints",
    "as_a": "teacher",
    "i_want": "only the owner to publish, archive or delete a rubric",
    "so_that": "my rubrics are safe",
    "acceptance_criteria": ["An unauthenticated request to a rubric endpoint returns 401."],
}
REQUEST = "A rubric set is deleted when I send the delete request from a private window."

VIEWS = (
    "from rest_framework import viewsets\n"
    "class RubricSetViewSet(viewsets.ModelViewSet):\n"
    "    def publish(self, request, pk=None):\n        return None\n"
    "    def create_draft_copy(self, request, pk=None):\n        return None\n"
)


def write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def project(root: Path) -> list[str]:
    files = {
        "backend/apps/rubrics/views.py": VIEWS,
        "backend/apps/rubrics/urls.py": "urlpatterns = []\n",
        "backend/apps/rubrics/permissions.py": "class IsOwnerOrAdmin: pass\n",
        "backend/apps/rubrics/models.py": "class RubricSet: pass\n",
        "backend/apps/students/views.py": "class StudentView: pass\n",
        "backend/apps/rubrics/migrations/0001_initial.py": "rubric rubric rubric\n",
        "backend/tests/test_rubrics.py": "rubric rubric rubric rubric\n",
        "frontend/src/api/auth.ts": AUTH_TS,
        "frontend/src/api/rubrics.ts": client("rubrics"),
        "frontend/src/api/school.ts": client("school"),
        "frontend/package-lock.json": "rubric " * 50,
    }
    write(root, files)
    return sorted(files)


# ----- choosing and cutting ----------------------------------------------------------------


def test_the_search_words_come_from_the_story_and_the_request() -> None:
    terms = terms_of(STORY["title"], STORY["i_want"], REQUEST)

    assert "rubric" in terms and "delete" in terms and "publish" in terms
    assert "only" not in terms and "that" not in terms  # too common to search for
    assert terms.index("rubric") < terms.index("window")  # the most repeated word first


def test_files_that_mention_the_story_are_chosen_and_tests_and_migrations_are_not(
    tmp_path: Path,
) -> None:
    names = project(tmp_path)

    chosen = choose_files(tmp_path, names, terms_of(STORY["title"], STORY["i_want"], REQUEST))
    paths = [c.path for c in chosen]

    assert paths[0] == "backend/apps/rubrics/views.py"
    assert not any("migrations" in p or "tests/" in p or p.endswith(".json") for p in paths)
    assert "backend/apps/students/views.py" not in paths


def test_neighbours_that_complete_the_picture_and_the_shared_helper_file_come_along(
    tmp_path: Path,
) -> None:
    names = project(tmp_path)

    chosen = {c.path: c.why for c in choose_files(tmp_path, names, ["viewset", "publish"], limit=1)}

    assert chosen["backend/apps/rubrics/urls.py"].startswith(
        "next to backend/apps/rubrics/views.py"
    )
    assert "backend/apps/rubrics/permissions.py" in chosen
    assert "backend/apps/rubrics/models.py" in chosen
    assert "shared request helper authenticatedFetch" in chosen["frontend/src/api/auth.ts"]


def test_no_words_means_no_files(tmp_path: Path) -> None:
    assert choose_files(tmp_path, project(tmp_path), []) == []


def test_a_short_file_is_shown_whole_with_line_numbers() -> None:
    assert excerpt("a = 1\nb = 2\n", ["a"]) == "L1: a = 1\nL2: b = 2"


def test_a_long_file_is_cut_to_windows_around_the_matches_and_its_top() -> None:
    lines = [f"line {i}" for i in range(1, 600)]
    lines[300] = "def copy_the_rubric_here(): pass"
    text = "\n".join(lines)

    shown = excerpt(text, ["rubric"], budget=2500)

    assert "L301: def copy_the_rubric_here(): pass" in shown
    assert "L1: line 1" in shown and "L590" not in shown
    assert "..." in shown and len(shown) <= 2700


def test_the_excerpts_stay_within_the_total_budget(tmp_path: Path) -> None:
    write(tmp_path, {f"src/f{i}.py": "x = 1\n" * 3000 for i in range(20)})
    chosen = [Chosen(f"src/f{i}.py", 1, "test") for i in range(20)]

    shown = build_excerpts(tmp_path, chosen, ["x"], total=1_800)

    assert len(shown.text) <= 1_800 + 400 and 0 < len(shown.files) < 20
    assert list(shown.coverage) == shown.files


@pytest.mark.parametrize(
    ("where", "path"),
    [
        ("backend/apps/rubrics/views.py:176", "backend/apps/rubrics/views.py"),
        ("backend/apps/rubrics/views.py:10-30", "backend/apps/rubrics/views.py"),
        ("frontend/src/api/auth.ts", "frontend/src/api/auth.ts"),
        ("somewhere in the code", ""),
        ("", ""),
    ],
)
def test_a_place_is_a_path_and_maybe_a_line(where: str, path: str) -> None:
    assert path_of(where) == path


# ----- the agent's answer ------------------------------------------------------------------

REPORT: dict[str, Any] = {
    "summary": "Rubrics are served by one viewset with no permission class.",
    "current_behaviour": [
        {"what": "Anyone can publish", "where": "backend/apps/rubrics/views.py:3"}
    ],
    "entry_points": [
        {
            "name": "POST /api/rubrics/<pk>/create_draft_copy/",
            "where": "backend/apps/rubrics/views.py:5",
            "today": "copies a rubric; open to everyone",
            "relevance": "related",
        },
        {
            "name": "POST /api/rubrics/<pk>/publish/",
            "where": "backend/apps/rubrics/imaginary.py:9",
            "today": "publishes",
            "relevance": "must_change",
        },
    ],
    "existing_mechanisms": [
        {
            "name": "authenticatedFetch",
            "where": "frontend/src/api/auth.ts:10",
            "use_for": "send the token and renew it",
        }
    ],
    "siblings_and_callers": [
        {
            "what": "create_draft_copy builds a RubricSet without created_by",
            "where": "backend/apps/rubrics/views.py:5",
            "risk": "the copy has no owner",
        }
    ],
    "open_points": ["Who may read rubrics?"],
}


def test_a_report_is_read_from_a_fenced_answer_and_capped() -> None:
    many = {**REPORT, "current_behaviour": [{"what": f"b{i}"} for i in range(40)]}

    report = parse_investigation("```json\n" + json.dumps(many) + "\n```")

    assert len(report.current_behaviour) == 12 and report.entry_points[0].relevance == "related"


@pytest.mark.parametrize("raw", ["", "not json", "[1, 2]", '{"entry_points": "no"}'])
def test_an_unusable_answer_says_what_is_wrong(raw: str) -> None:
    with pytest.raises(InvestigationParseError):
        parse_investigation(raw)


def test_places_the_model_names_are_checked_against_the_checkout(tmp_path: Path) -> None:
    project(tmp_path)

    checked, bad = verify(Investigation.model_validate(REPORT), tmp_path)

    assert bad == 1
    assert checked.entry_points[0].where == "backend/apps/rubrics/views.py:5"
    assert checked.entry_points[1].where.endswith("(not found in the repository)")


def test_the_report_text_names_the_files_and_each_finding() -> None:
    text = render_investigation(
        Investigation.model_validate(REPORT), ["a.py", "b.py"], "abcdef0123456789"
    )

    assert "2 files of the repository at commit abcdef01: a.py, b.py" in text
    assert "[related] POST /api/rubrics/<pk>/create_draft_copy/" in text
    assert "copies a rubric; open to everyone" in text
    assert "use it; do not write a second one" in text
    assert "the copy has no owner" in text and "Who may read rubrics?" in text


# ----- the service -------------------------------------------------------------------------


class FakeGitLab:
    def __init__(self, source: Path, *, fail_clone: bool = False) -> None:
        self.source = source
        self.fail_clone = fail_clone
        self.clones = 0

    def verify_repository(self, workflow_id: str, *, force_refresh: bool = False) -> Any:
        return SimpleNamespace(path_with_namespace="group/app", base_branch="production")

    def clone_repository(self, workspace: Any, *, depth: int | None = None) -> Any:
        if self.fail_clone:
            raise RuntimeError("clone failed")
        self.clones += 1
        workspace.repo_path.mkdir(parents=True)
        for path in self.source.rglob("*"):
            if path.is_file():
                target = workspace.repo_path / path.relative_to(self.source)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(path.read_bytes())
        return SimpleNamespace(
            repo_path=workspace.repo_path, base_branch="production", base_commit_sha="a" * 40
        )


class Steps:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    def step_started(self, stage: str, text: str) -> None:
        self.calls.append(("start", stage, text))

    def step_finished(self, stage: str, result: str | None = None, *, ok: bool = True) -> None:
        self.calls.append(("end", stage, result or "", "ok" if ok else "failed"))

    def attempt_started(self, *args: Any) -> None:
        self.calls.append(("attempt", str(args[1])))

    def attempt_failed(self, *args: Any) -> None:
        self.calls.append(("failed", str(args[1])))

    def token(self, text: str) -> None: ...

    def thinking(self, chars: int) -> None: ...

    def line(self, stage: str, text: str) -> None: ...


def service(
    tmp_path: Path, responses: list[str], **kwargs: Any
) -> tuple[InvestigationService, FakeLLMProvider, FakeGitLab, Steps]:
    source = tmp_path / "source"
    source.mkdir()
    project(source)
    gitlab = FakeGitLab(source, fail_clone=kwargs.pop("fail_clone", False))
    llm = FakeLLMProvider(responses=responses)
    steps = Steps()
    built = InvestigationService(
        gitlab,
        WorkspaceManager(tmp_path / "workspaces"),
        InvestigatorAgent(llm),
        progress=steps,  # type: ignore[arg-type]
        file_lister=lambda root: sorted(
            str(p.relative_to(root)).replace("\\", "/") for p in root.rglob("*") if p.is_file()
        ),
    )
    return built, llm, gitlab, steps


import uuid  # noqa: E402


def test_the_service_reads_the_story_s_files_asks_once_and_checks_the_answer(
    tmp_path: Path,
) -> None:
    built, llm, gitlab, steps = service(tmp_path, [json.dumps(REPORT)])

    result = built.investigate(
        uuid.uuid4(), STORY, request_text=REQUEST, facts_text="endpoints: ..."
    )

    assert result is not None and result.attempts == 1 and gitlab.clones == 1
    assert result.commit_sha == "a" * 40 and result.unverified == 1
    assert "backend/apps/rubrics/views.py" in result.files
    assert result.run_metadata()["unverified_places"] == 1
    prompt = llm.calls[0][1].content
    assert "Protect rubric endpoints" in prompt and REQUEST in prompt
    assert "endpoints: ..." in prompt and "class RubricSetViewSet" in prompt
    assert "L2: class RubricSetViewSet" in prompt  # excerpts carry line numbers
    texts = [c[2] for c in steps.calls if c[0] == "start"]
    assert texts[0].startswith("Verifying read access") and texts[1].startswith("Cloning")
    assert any("Finding the files" in t for t in texts) and any(
        "Checking the answer" in t for t in texts
    )
    assert all(c[3] == "ok" for c in steps.calls if c[0] == "end")


def test_a_bad_answer_is_asked_again_with_the_reason(tmp_path: Path) -> None:
    built, llm, _, steps = service(tmp_path, ["not json at all", json.dumps(REPORT)])

    result = built.investigate(uuid.uuid4(), STORY, request_text=REQUEST)

    assert result is not None and result.attempts == 2
    assert "could not be used" in llm.calls[1][-1].content
    assert ("failed", "1") in steps.calls


def test_two_bad_answers_give_nothing_and_do_not_raise(tmp_path: Path) -> None:
    built, _, _, _ = service(tmp_path, ["no", "still no"])

    assert built.investigate(uuid.uuid4(), STORY, request_text=REQUEST) is None


def test_a_repository_that_cannot_be_cloned_gives_nothing_and_does_not_raise(
    tmp_path: Path,
) -> None:
    built, llm, _, steps = service(tmp_path, [json.dumps(REPORT)], fail_clone=True)

    assert built.investigate(uuid.uuid4(), STORY, request_text=REQUEST) is None
    assert llm.calls == []
    failed = [c for c in steps.calls if c[0] == "end" and c[3] == "failed"]
    assert failed and "clone failed" in failed[0][2]


def test_a_story_that_matches_no_file_does_not_call_the_model(tmp_path: Path) -> None:
    built, llm, _, _ = service(tmp_path, [json.dumps(REPORT)])
    story = {
        "title": "Zzzz qqqq",
        "i_want": "wwww xxxx",
        "so_that": "yyyy",
        "acceptance_criteria": [],
    }

    assert built.investigate(uuid.uuid4(), story, request_text="") is None
    assert llm.calls == []
