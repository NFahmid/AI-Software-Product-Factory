"""The UI checks never leave the Engineer without a version that passes.

Two cases seen in real runs:

* The pages load data from an API the sandbox cannot reach. The visual check blamed the change, and
  its advice made the Engineer hide the API's errors, which the Reviewer then rejected.
* The design named a component the page never had. UI-08 failed every version without it, the
  Reviewer every version with it.

The sandbox is a fake that writes the manifest the preview image would write.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gtaf_factory.agents.repo_profile.style import collect_style_facts
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.factory_common.ui_check.changes import collect_changes
from gtaf_factory.factory_common.ui_check.core import check
from gtaf_factory.factory_common.ui_check.vocab import build_vocab
from gtaf_factory.orchestrator.ui_check import preview, service
from gtaf_factory.orchestrator.ui_check.preview import (
    PREVIEW_DIR,
    PreviewDeps,
    VisualCheck,
    _Target,
    judge,
)
from gtaf_factory.schemas.ci_result import CheckStatus
from gtaf_factory.validation_engine.config import PreviewConfig
from tests.ui_check.support import FILES, git, make_repo, write
from tests.ui_check.test_preview import PALETTE, TARGETS, page
from tests.validation_engine.support import sandbox_result

REFUSED = "AxiosError: connect ECONNREFUSED 127.0.0.1:80"


# ----- judging: did the change break the page? ---------------------------------------------------


def alone(*, new: bool = False) -> list[_Target]:
    return [_Target(route="/", path="pages/index.jsx", new=new)]


def test_a_page_that_failed_before_the_change_too_is_not_a_finding() -> None:
    broken = {"pages": [page("c0", 375, status=500), page("r0", 375)]}

    outcome = judge(broken, TARGETS, PALETTE, {0: False})

    assert not outcome.findings
    assert outcome.skipped and "did not render before the change either" in outcome.skipped


def test_a_page_the_change_broke_still_blocks_and_the_fix_is_not_to_hide_the_error() -> None:
    broken = {"pages": [page("c0", 375, status=500)]}

    # Even with an unreachable API in the log: the page rendered before, so the change broke it.
    [finding] = judge(broken, alone(), PALETTE, {0: True}, unreachable=True).findings

    assert finding["rule"] == "VIS-01" and finding["blocking"]
    assert "Do not hide the error" in finding["fix"]


def test_a_new_page_that_needs_unreachable_data_is_not_verified() -> None:
    manifest = {"pages": [page("c0", 375, status=500), page("r0", 375)]}
    targets = [
        _Target("/new", "pages/new.jsx", reference_route="/404", reference_path="p", new=True)
    ]

    assert judge(manifest, targets, PALETTE, unreachable=True).skipped
    [finding] = judge(manifest, targets, PALETTE).findings  # nothing else explains the failure
    assert finding["rule"] == "VIS-01"


def test_the_pages_that_did_render_are_still_judged() -> None:
    targets = [*alone(), _Target(route="/404", path="pages/404.jsx")]
    manifest = {"pages": [page("c0", 375, status=500), page("c1", 375, overflow=True)]}

    outcome = judge(manifest, targets, PALETTE, {0: False})

    assert outcome.skipped is None
    assert [f["rule"] for f in outcome.findings] == ["VIS-03"]
    assert any("not verified: / " in line and "needs no fix" in line for line in outcome.lines)


# ----- the whole check, with a second rendering at the base commit -------------------------------


class Sandbox:
    """Answers each capture with the statuses given for "now" and "before"."""

    def __init__(self, now: dict[str, int], before: dict[str, int], log: str = "") -> None:
        self.now, self.before, self.log = now, before, log
        self.requests: list[dict[str, Any]] = []
        self.base_page = ""

    def run(self, spec: Any, context: str | None = None) -> Any:
        if "capture.py" not in " ".join(spec.command):
            (spec.workspace_path / "node_modules" / "next").mkdir(parents=True)
            return sandbox_result()
        path = spec.workspace_path / spec.command[-1].removeprefix("/workspace/")
        request = json.loads(path.read_text(encoding="utf-8"))
        self.requests.append(request)
        is_base = path.name == "request-base.json"
        if is_base:
            base = spec.workspace_path / PREVIEW_DIR / "base"
            self.base_page = (base / "pages/index.jsx").read_text(encoding="utf-8")
            assert (base / "node_modules" / "next").is_dir()  # the installed dependencies
        status = self.before if is_base else self.now
        out = spec.workspace_path / request["out_dir"].removeprefix("/workspace/")
        records = []
        for item in request["routes"]:
            for width, _ in request["viewports"]:
                record = page(item["id"], width, status=status.get(item["route"], 200))
                record["route"] = item["route"]
                (out / record["screenshot"]).write_bytes(b"png")
                records.append(record)
        (out / "manifest.json").write_text(json.dumps({"pages": records}), encoding="utf-8")
        (out / "server.log").write_text(self.log, encoding="utf-8")
        return sandbox_result()


class Vision:
    """Keeps what the vision model would have been shown."""

    def __init__(self) -> None:
        self.shown: list[str] = []


def run_visual(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sandbox: Sandbox
) -> tuple[Any, list[dict[str, Any]], Vision, Path]:
    root, base = make_repo(tmp_path / "repo")
    style = collect_style_facts(root).model_dump()
    write(root, {"pages/index.jsx": FILES["pages/index.jsx"] + "// changed\n"})
    git(root, "commit", "-qam", "change")
    vision = Vision()
    monkeypatch.setattr(preview, "pinned_style", lambda *_: style)
    monkeypatch.setattr(VisualCheck, "_latest", lambda *_: None)
    monkeypatch.setattr(VisualCheck, "_compare_mockups", lambda *_: None)
    monkeypatch.setattr(
        VisualCheck, "_ask", lambda _s, _o, shots, *_a, **_k: vision.shown.extend(shots)
    )
    deps = PreviewDeps(
        runner=sandbox,  # type: ignore[arg-type]
        image="preview",
        report_dir=tmp_path / "report",
        agent=vision,  # type: ignore[arg-type]
    )
    run = SimpleNamespace(content={"iteration": 1, "base_commit": base})
    host_check = VisualCheck(None, deps).host_check(  # type: ignore[arg-type]
        uuid.uuid4(),
        run,  # type: ignore[arg-type]
        PreviewConfig(),
    )
    assert host_check is not None
    answer = host_check(root)
    assert answer is not None
    return *answer, vision, root


def test_an_unreachable_api_skips_the_check_and_the_model_never_sees_the_error_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = Sandbox(now={"/": 500}, before={"/": 500}, log=REFUSED)

    result, findings, vision, root = run_visual(tmp_path, monkeypatch, sandbox)

    assert result.status is CheckStatus.SKIPPED and not result.required and not findings
    assert "before the change" in result.failure_reason
    assert not vision.shown
    assert "// changed" not in sandbox.base_page  # it really was the version before the change
    before = sandbox.requests[1]
    assert [r["route"] for r in before["routes"]] == ["/"] and len(before["viewports"]) == 1
    assert git(root, "log", "-1", "--format=%s") == "change"  # the checkout did not move


def test_a_page_the_change_broke_fails_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = Sandbox(now={"/": 500}, before={"/": 200}, log=REFUSED)

    result, findings, _, _ = run_visual(tmp_path, monkeypatch, sandbox)

    assert result.status is CheckStatus.FAILED and result.required
    assert {f["rule"] for f in findings} == {"VIS-01"}


def test_nothing_is_rendered_twice_when_the_changed_pages_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = Sandbox(now={}, before={})

    result, _, vision, _ = run_visual(tmp_path, monkeypatch, sandbox)

    assert result.status is CheckStatus.PASSED and len(sandbox.requests) == 1
    assert any(s.label.startswith("CHANGED / ") for s in vision.shown)


# ----- UI-08 and the review ----------------------------------------------------------------------

DESIGN = {
    "element_specs": [{"element": "page", "build_with": "components/layout.jsx"}],
    "components_reused": [{"name": "NavBar", "path": "components/nav-bar.jsx"}],
}


def objected(monkeypatch: pytest.MonkeyPatch, *artefacts: tuple[ArtefactType, dict]) -> list[str]:
    rows = [SimpleNamespace(type=kind, content=content) for kind, content in artefacts]
    monkeypatch.setattr(
        service, "ArtefactService", lambda _db: SimpleNamespace(get_for_workflow=lambda _w: rows)
    )
    return service.objected_components(None, uuid.uuid4(), DESIGN)  # type: ignore[arg-type]


def test_ui_08_only_advises_once_a_review_objected_to_the_component(tmp_path: Path) -> None:
    root, base = make_repo(tmp_path / "repo")
    vocab = build_vocab(collect_style_facts(root).model_dump(), base=base)
    about = FILES["pages/about.jsx"]
    write(root, {"pages/about.jsx": about.replace("<h1", "<h1 ", 1) + "// changed\n"})

    def ui_08(objections: list[str]) -> list[Any]:
        design = {**DESIGN, "objected": objections}
        found = check(collect_changes(root, base), {**vocab, "design": design})
        return [v for v in found if v.rule == "UI-08"]

    [demanded] = ui_08([])
    assert demanded.blocking and "nav-bar.jsx" in demanded.message
    [advice] = ui_08(["components/nav-bar.jsx"])
    assert not advice.blocking and "A review objected to it" in advice.message


def test_a_blocking_finding_or_a_persons_comment_names_the_component(monkeypatch) -> None:
    issue = {"description": "The change adds a NavBar the story did not ask for."}
    review = (ArtefactType.REVIEW_REPORT, {"blocking_issues": [issue]})
    comment = (
        ArtefactType.MR_REVIEW_FEEDBACK,
        {"threads": [{"body": "please drop components/nav-bar.jsx here"}]},
    )
    assert objected(monkeypatch, review) == ["components/nav-bar.jsx"]
    assert objected(monkeypatch, comment) == ["components/nav-bar.jsx"]


def test_other_findings_leave_the_rule_as_it_is(monkeypatch) -> None:
    unrelated = {"description": "The page layout breaks on a phone.", "suggested_fix": None}
    advisory = {"description": "NavBar could be simpler."}
    review = {"blocking_issues": [unrelated], "non_blocking_issues": [advisory]}

    # "page" and "layout" are ordinary words, and an advisory remark is no objection.
    assert objected(monkeypatch, (ArtefactType.REVIEW_REPORT, review)) == []
