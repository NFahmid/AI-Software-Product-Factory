"""Before/after screenshots of an iteration, with a fake sandbox runner (P3-WU-3).

Real: git against a local bare remote, the local copy service, the database, ``compare.py`` (run on
the host with Pillow), the workspace manager. Fake: only the sandbox runner, which "renders" a page
by reading a colour from the page file in the checkout. So the same route looks different before
and after a commit, a page can be broken or missing, and every call the service makes is recorded.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402
from sqlalchemy import select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from gtaf_factory.database.models import LocalCopyVersion  # noqa: E402
from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager  # noqa: E402
from gtaf_factory.orchestrator.local_copies.layout import CopyLayout, copy_folder_name  # noqa: E402
from gtaf_factory.orchestrator.local_copies.models import LocalCopyConfig  # noqa: E402
from gtaf_factory.orchestrator.local_copies.shots import service as shot_module  # noqa: E402
from gtaf_factory.orchestrator.local_copies.shots.models import Manifest  # noqa: E402
from gtaf_factory.orchestrator.local_copies.shots.service import ShotService  # noqa: E402
from gtaf_factory.validation_engine.config import PreviewConfig  # noqa: E402
from tests.local_copies.conftest import make_workflow  # noqa: E402
from tests.local_copies.support import BRANCH, HOST, Env  # noqa: E402

COMPARE = (
    Path(__file__).resolve().parents[2] / "gtaf_factory" / "sandbox" / "preview" / "compare.py"
)
spec = importlib.util.spec_from_file_location("preview_compare", COMPARE)
assert spec is not None and spec.loader is not None
compare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compare)

COLOURS = {
    "white": (250, 250, 250),
    "red": (220, 30, 30),
    "blue": (30, 30, 220),
    "green": (30, 180, 60),
}
FILES = {
    "pages/about.tsx": "// color=white\nabout\n",
    "pages/index.tsx": "// color=white\nhome\n",
    "package.json": "{}\n",
}
STYLE = {
    "ui_index": [
        {"path": "pages/about.tsx", "kind": "page", "imports": []},
        {"path": "pages/index.tsx", "kind": "page", "imports": []},
    ],
    "components": [],
}
PREVIEW = PreviewConfig(
    install="npm ci", start="node server.js", viewports=[[375, 812], [1280, 800]], max_routes=5
)


def host_path(repo: Path, container_path: str) -> Path:
    return repo / container_path.removeprefix("/workspace/")


class FakeRunner:
    """Pretends to be the preview image: installs, renders pages, compares screenshots."""

    policy = None

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.install_fails = False
        self.explode_on: str | None = None
        self.skip_compare = False

    def run(self, spec: Any, *, context: str = "validation") -> Any:
        command = spec.command
        repo = Path(spec.workspace_path)
        if command[0] == "python3" and command[1].endswith("capture.py"):
            return self._capture(repo, command[2])
        if command[0] == "python3" and command[1].endswith("compare.py"):
            return self._compare(repo, command[2])
        return self._install(repo)

    def _maybe_explode(self, what: str) -> None:
        if self.explode_on == what:
            raise RuntimeError(f"docker exploded during {what}")

    def _install(self, repo: Path) -> Any:
        self._maybe_explode("install")
        self.calls.append("install")
        if self.install_fails:
            return SimpleNamespace(exit_code=1, stdout="", stderr="npm ERR! registry unreachable")
        (repo / "node_modules" / "next").mkdir(parents=True, exist_ok=True)
        return SimpleNamespace(exit_code=0, stdout="", stderr="")

    def _capture(self, repo: Path, request_path: str) -> Any:
        request = json.loads(host_path(repo, request_path).read_text(encoding="utf-8"))
        out = host_path(repo, request["out_dir"])
        self._maybe_explode(f"capture:{out.name}")
        self.calls.append(f"capture:{out.name}")
        assert request["stable"] is True and request["max_height"] > 0  # the stable options
        out.mkdir(parents=True, exist_ok=True)
        pages = []
        for item in request["routes"]:
            file = (
                repo
                / "pages"
                / ("index.tsx" if item["route"] == "/" else item["route"].strip("/") + ".tsx")
            )
            for width, height in request["viewports"]:
                record: dict[str, Any] = {
                    "id": item["id"],
                    "route": item["route"],
                    "viewport": [width, height],
                    "console_errors": [],
                }
                text = file.read_text(encoding="utf-8") if file.is_file() else None
                if text is None:
                    record.update(status=404, text_chars=0)
                elif "BROKEN" in text:
                    record.update(
                        status=500,
                        text_chars=0,
                        error="render failed",
                        console_errors=["TypeError: x"],
                    )
                else:
                    colour = COLOURS[re.search(r"color=(\w+)", text).group(1)]  # type: ignore[union-attr]
                    name = f"{item['id']}-{width}x{height}.png"
                    Image.new("RGB", (width, 300), colour).save(out / name)
                    record.update(status=200, text_chars=20, screenshot=name)
                pages.append(record)
        (out / "manifest.json").write_text(json.dumps({"pages": pages, "error": None}))
        return SimpleNamespace(exit_code=0, stdout="", stderr="")

    def _compare(self, repo: Path, request_path: str) -> Any:
        self._maybe_explode("compare")
        self.calls.append("compare")
        if self.skip_compare:
            return SimpleNamespace(exit_code=1, stdout="", stderr="no compare.py in this image")
        request = json.loads(host_path(repo, request_path).read_text(encoding="utf-8"))
        results = {}
        for pair in request["pairs"]:
            results[pair["id"]] = compare.compare_pair(
                host_path(repo, pair["before"]),
                host_path(repo, pair["after"]),
                host_path(repo, pair["out"]),
                request["threshold"],
            )
        host_path(repo, request["result"]).write_text(json.dumps({"pairs": results}))
        return SimpleNamespace(exit_code=0, stdout="", stderr="")


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path, FILES)


@pytest.fixture(autouse=True)
def style(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shot_module, "pinned_style", lambda db, wf: STYLE)


def layout_of(env: Env) -> CopyLayout:
    i = env.identity
    return CopyLayout(env.root, copy_folder_name(i.gitlab_url, i.project_path, i.base_branch))


def shots_service(
    env: Env, db: Session, runner: FakeRunner, config: PreviewConfig | None = PREVIEW
) -> tuple[ShotService, Any]:
    copies = env.service(db)

    @contextmanager
    def session() -> Iterator[Session]:
        try:
            yield db
        finally:
            db.rollback()

    service = ShotService(
        session,
        LocalCopyConfig(enabled=True, root=env.root),
        copies=copies,
        host=HOST,
        gitlab_for=lambda _c: env.gitlab,
        workspaces=WorkspaceManager(env.tmp_path / "ws"),
        runner=runner,  # type: ignore[arg-type]
        image="ai-factory-preview:0.2.0",
        preview_config_for=lambda wf: config,
    )
    return service, copies


def start(env: Env, db: Session):  # type: ignore[no-untyped-def]
    """A prepared copy and a workflow with nothing synced yet: (copies service, workflow, base)."""
    copies = env.service(db)
    wf = make_workflow(db)
    base = env.remote_sha("main")
    assert copies.prepare(wf.workflow_id, env.identity, env.gitlab).status.value == "READY"
    return copies, wf, base


def sync(env: Env, copies, wf, base, iteration: int, name: str, text: str) -> str:  # type: ignore[no-untyped-def]
    sha = env.push_commit(BRANCH, name, text)
    out = copies.sync_iteration(wf.workflow_id, env.run(iteration, sha, base), env.gitlab)
    assert out.status.value == "SYNCED", out.reason
    return sha


def manifest_of(outcome) -> Manifest:  # type: ignore[no-untyped-def]
    assert outcome.folder is not None
    return Manifest.model_validate_json((outcome.folder / "manifest.json").read_text("utf-8"))


def leftovers(env: Env) -> list[str]:
    root = env.tmp_path / "ws"
    return [str(p) for p in root.glob("*/*")] if root.exists() else []


def entries(outcome, route: str):  # type: ignore[no-untyped-def]
    return [e for e in outcome.manifest.entries if e.route == route]


# ----- the happy path -------------------------------------------------------------------------


def test_a_changed_page_gets_before_after_and_difference_at_both_viewports(
    env: Env, db: Session
) -> None:
    runner = FakeRunner()
    service, _ = shots_service(env, db, runner)
    copies, wf, base = start(env, db)
    head_before = (layout_of(env).repo / ".git" / "HEAD").read_text()
    sync(env, copies, wf, base, 1, "pages/about.tsx", "// color=red\nabout\n")
    copy_head = (layout_of(env).repo / ".git" / "HEAD").read_text()

    outcome = service.capture_iteration(wf.workflow_id, 1)

    assert outcome.status == "done" and outcome.routes == 2 and outcome.captured == 2
    assert runner.calls == ["install", "capture:after", "capture:before", "compare"]
    about = entries(outcome, "/about")
    assert sorted(e.viewport[0] for e in about) == [375, 1280]
    for entry in about:
        assert entry.state == "compared" and entry.kind == "changed"
        assert entry.changed_ratio is not None and entry.changed_ratio > 0.5
        assert entry.status_before == 200 and entry.status_after == 200 and entry.error is None
        for name in (entry.before, entry.after, entry.diff):
            assert name is not None and (outcome.folder / name).is_file()  # type: ignore[operator]
    assert entries(outcome, "/") == []  # the home page was not changed
    assert manifest_of(outcome) == outcome.manifest
    assert leftovers(env) == []  # the disposable workspace is gone
    # the local copy's own working tree was never touched by the capture
    assert (layout_of(env).repo / ".git" / "HEAD").read_text() == copy_head
    assert head_before  # (just proving the file was readable)
    shots = db.scalars(select(LocalCopyVersion)).one().iterations[0]["shots"]
    assert shots == {"status": "done", "reason": None, "routes": 2, "captured": 2}


def test_the_before_shots_are_cached_and_a_later_iteration_only_renders_after(
    env: Env, db: Session
) -> None:
    runner = FakeRunner()
    service, _ = shots_service(env, db, runner)
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "pages/about.tsx", "// color=red\nabout\n")
    service.capture_iteration(wf.workflow_id, 1)
    cache = layout_of(env).path / "shots-cache" / base
    assert len(list(cache.glob("*.png"))) == 2

    runner.calls.clear()
    sync(env, copies, wf, base, 2, "pages/about.tsx", "// color=blue\nabout\n")
    second = service.capture_iteration(wf.workflow_id, 2)

    assert second.status == "done"
    assert runner.calls == ["install", "capture:after", "compare"]  # no baseline checkout at all
    assert all(e.state == "compared" for e in second.manifest.entries)  # type: ignore[union-attr]
    # iteration 1's files are still there, beside iteration 2's
    version_dir = layout_of(env).version_dir(str(wf.workflow_id)) / "shots"
    assert sorted(p.name for p in version_dir.iterdir()) == ["iter-1", "iter-2"]


def test_a_changed_dependency_manifest_reinstalls_for_the_baseline(env: Env, db: Session) -> None:
    runner = FakeRunner()
    service, _ = shots_service(env, db, runner)
    copies, wf, base = start(env, db)
    env.push_commit(BRANCH, "package.json", '{"dependencies": {"left-pad": "1"}}\n')
    sync(env, copies, wf, base, 1, "pages/about.tsx", "// color=red\nabout\n")

    outcome = service.capture_iteration(wf.workflow_id, 1)

    assert outcome.status == "done"
    assert runner.calls == ["install", "capture:after", "install", "capture:before", "compare"]


def test_a_new_page_has_no_before_and_no_baseline_render(env: Env, db: Session) -> None:
    runner = FakeRunner()
    service, _ = shots_service(env, db, runner)
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "pages/contact.tsx", "// color=green\ncontact\n")

    outcome = service.capture_iteration(wf.workflow_id, 1)

    assert runner.calls == ["install", "capture:after"]  # nothing to render at the baseline
    for entry in entries(outcome, "/contact"):
        assert entry.kind == "new" and entry.state == "new_page"
        assert entry.before is None and entry.diff is None and entry.after is not None


def test_a_page_that_stops_rendering_is_shown_with_its_before(env: Env, db: Session) -> None:
    runner = FakeRunner()
    service, _ = shots_service(env, db, runner)
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "pages/about.tsx", "// color=red\nBROKEN\n")

    outcome = service.capture_iteration(wf.workflow_id, 1)

    assert outcome.status == "done"
    for entry in entries(outcome, "/about"):
        assert entry.state == "after_failed" and entry.before is not None
        assert entry.after is None and entry.diff is None
        assert entry.status_after == 500 and entry.errors_after == ["TypeError: x"]
        assert entry.error == "render failed"


def test_a_route_that_did_not_exist_at_the_baseline_is_a_new_page(env: Env, db: Session) -> None:
    runner = FakeRunner()
    service, _ = shots_service(
        env, db, runner, PreviewConfig(routes=["/pricing"], install="npm ci")
    )
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "pages/pricing.tsx", "// color=green\npricing\n")
    # an extra route (always captured) that only exists after the change
    outcome = service.capture_iteration(wf.workflow_id, 1)
    states = {e.state for e in entries(outcome, "/pricing")}
    assert states == {"new_page"}  # the 404 at the baseline is not "failed to render before"


def test_a_page_deleted_by_the_iteration_is_listed_not_rendered(env: Env, db: Session) -> None:
    runner = FakeRunner()
    service, _ = shots_service(env, db, runner)
    copies, wf, base = start(env, db)
    env.push_commit(BRANCH, "pages/about.tsx", "// color=red\nabout\n")
    # delete the page file in a second commit
    work = env.tmp_path / "work-del"
    from tests.local_copies.support import git

    git(env.tmp_path, "clone", "-q", str(env.bare), str(work))
    git(work, "checkout", "-q", BRANCH)
    (work / "pages" / "about.tsx").unlink()
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "delete")
    git(work, "push", "-q", "origin", BRANCH)
    sha = git(work, "rev-parse", "HEAD")
    assert copies.sync_iteration(
        wf.workflow_id, env.run(1, sha, base), env.gitlab
    ).status.value == ("SYNCED")

    outcome = service.capture_iteration(wf.workflow_id, 1)

    assert outcome.status == "skipped" and runner.calls == []
    assert [r.route for r in outcome.manifest.removed_pages] == ["/about"]  # type: ignore[union-attr]


# ----- nothing to do, or cannot ---------------------------------------------------------------


def test_an_iteration_that_changed_no_page_runs_nothing(env: Env, db: Session) -> None:
    runner = FakeRunner()
    service, _ = shots_service(env, db, runner)
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "README.md", "changed readme\n")
    outcome = service.capture_iteration(wf.workflow_id, 1)
    assert outcome.status == "no_ui" and runner.calls == [] and leftovers(env) == []
    shots = db.scalars(select(LocalCopyVersion)).one().iterations[0]["shots"]
    assert shots["status"] == "no_ui"


def test_without_a_preview_section_nothing_is_captured(env: Env, db: Session) -> None:
    runner = FakeRunner()
    service, _ = shots_service(env, db, runner, config=None)
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "pages/about.tsx", "// color=red\nabout\n")
    outcome = service.capture_iteration(wf.workflow_id, 1)
    assert outcome.status == "skipped" and "preview" in (outcome.reason or "")
    assert runner.calls == []


def test_a_dynamic_route_without_a_value_is_listed_as_not_captured(env: Env, db: Session) -> None:
    runner = FakeRunner()
    service, _ = shots_service(env, db, runner)
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "pages/books/[bookId].tsx", "// color=red\nbook\n")
    shot_module.pinned_style = lambda db, wf: {  # type: ignore[assignment]
        "ui_index": [{"path": "pages/books/[bookId].tsx", "kind": "page", "imports": []}],
        "components": [],
    }
    outcome = service.capture_iteration(wf.workflow_id, 1)
    assert outcome.status == "skipped" and runner.calls == []
    (skipped,) = outcome.manifest.not_captured  # type: ignore[union-attr]
    assert skipped.route == "/books/[bookId]" and "needs a value for bookId" in skipped.reason


def test_a_failed_install_is_recorded_and_the_workflow_is_unaffected(env: Env, db: Session) -> None:
    runner = FakeRunner()
    runner.install_fails = True
    service, _ = shots_service(env, db, runner)
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "pages/about.tsx", "// color=red\nabout\n")
    outcome = service.capture_iteration(wf.workflow_id, 1)
    assert outcome.status == "failed" and "installing the dependencies failed" in (
        outcome.reason or ""
    )
    assert leftovers(env) == []
    shots = db.scalars(select(LocalCopyVersion)).one().iterations[0]["shots"]
    assert shots["status"] == "failed" and "npm ERR" in shots["reason"]


@pytest.mark.parametrize("where", ["install", "capture:after", "capture:before", "compare"])
def test_an_exception_anywhere_is_contained_and_the_workspace_removed(
    env: Env, db: Session, where: str
) -> None:
    runner = FakeRunner()
    runner.explode_on = where
    service, _ = shots_service(env, db, runner)
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "pages/about.tsx", "// color=red\nabout\n")
    outcome = service.capture_iteration(wf.workflow_id, 1)  # never raises
    assert leftovers(env) == []
    if where == "compare":  # a failed compare only means no difference image
        assert outcome.status == "done"
        assert all(e.diff is None for e in outcome.manifest.entries)  # type: ignore[union-attr]
        assert all("difference image" in (e.error or "") for e in outcome.manifest.entries)  # type: ignore[union-attr]
    else:
        assert outcome.status == "failed" and "exploded" in (outcome.reason or "")


def test_an_old_image_without_compare_still_gives_before_and_after(env: Env, db: Session) -> None:
    runner = FakeRunner()
    runner.skip_compare = True
    service, _ = shots_service(env, db, runner)
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "pages/about.tsx", "// color=red\nabout\n")
    outcome = service.capture_iteration(wf.workflow_id, 1)
    for entry in outcome.manifest.entries:  # type: ignore[union-attr]
        assert entry.before and entry.after and entry.diff is None and entry.changed_ratio is None


def test_the_capture_of_an_unknown_iteration_or_workflow_is_a_skip(env: Env, db: Session) -> None:
    service, _ = shots_service(env, db, FakeRunner())
    copies, wf, base = start(env, db)
    assert service.capture_iteration(wf.workflow_id, 1).status == "skipped"  # nothing synced
    assert service.capture_iteration(make_workflow(db).workflow_id, 1).status == "skipped"


# ----- what is copied out ---------------------------------------------------------------------


def test_files_over_the_size_cap_are_not_copied(
    env: Env, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = FakeRunner()
    service, _ = shots_service(env, db, runner)
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "pages/about.tsx", "// color=red\nabout\n")
    monkeypatch.setattr(shot_module, "MAX_PNG_BYTES", 200)  # smaller than any screenshot
    outcome = service.capture_iteration(wf.workflow_id, 1)
    assert outcome.status == "failed"  # nothing usable was captured
    assert list(outcome.folder.glob("*.png")) == []  # type: ignore[union-attr]


def test_a_total_over_the_iteration_cap_stops_copying(
    env: Env, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = FakeRunner()
    service, _ = shots_service(env, db, runner)
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "pages/about.tsx", "// color=red\nabout\n")
    monkeypatch.setattr(shot_module, "MAX_ITERATION_BYTES", 2500)
    outcome = service.capture_iteration(wf.workflow_id, 1)
    sizes = [p.stat().st_size for p in outcome.folder.glob("*.png")]  # type: ignore[union-attr]
    assert 0 < len(sizes) < 12 and sum(sizes) <= 2500


@pytest.mark.skipif(os.name == "nt", reason="creating symlinks needs elevation on Windows")
def test_a_symlink_in_the_output_is_ignored(env: Env, db: Session) -> None:
    class Linking(FakeRunner):
        def _capture(self, repo: Path, request_path: str) -> Any:
            result = super()._capture(repo, request_path)
            out = host_path(repo, json.loads(host_path(repo, request_path).read_text())["out_dir"])
            secret = repo.parent / "secret.png"
            secret.write_bytes(b"\x89PNG\r\n\x1a\nsecret")
            for png in out.glob("*.png"):
                png.unlink()
                os.symlink(secret, png)
            return result

    service, _ = shots_service(env, db, Linking())
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "pages/about.tsx", "// color=red\nabout\n")
    outcome = service.capture_iteration(wf.workflow_id, 1)
    assert list(outcome.folder.glob("*after.png")) == []  # type: ignore[union-attr]


def test_the_manifest_only_names_files_that_exist_and_match_the_pattern(
    env: Env, db: Session
) -> None:
    service, _ = shots_service(env, db, FakeRunner())
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "pages/about.tsx", "// color=red\nabout\n")
    outcome = service.capture_iteration(wf.workflow_id, 1)
    for name in outcome.manifest.files():  # type: ignore[union-attr]
        assert (outcome.folder / name).is_file()  # type: ignore[operator]
        assert re.fullmatch(r"[0-9a-f]{16}-\d+x\d+-(before|after|diff)\.png", name)


def test_a_rerun_replaces_the_iterations_shots(env: Env, db: Session) -> None:
    runner = FakeRunner()
    service, _ = shots_service(env, db, runner)
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "pages/about.tsx", "// color=red\nabout\n")
    first = service.capture_iteration(wf.workflow_id, 1)
    stale = first.folder / "stale.txt"  # type: ignore[operator]
    stale.write_text("left over")
    second = service.capture_iteration(wf.workflow_id, 1)
    assert second.status == "done" and not stale.exists()


class NoWorkspaces:
    """A workspace factory that must never be asked for a workspace."""

    def create(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("an iteration without pages must not clone anything")


def test_an_iteration_that_changed_no_page_does_not_even_clone(env: Env, db: Session) -> None:
    runner = FakeRunner()
    service, _ = shots_service(env, db, runner)
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "README.md", "only the readme\n")
    service._workspaces = NoWorkspaces()  # noqa: SLF001
    outcome = service.capture_iteration(wf.workflow_id, 1)
    assert outcome.status == "no_ui" and runner.calls == []


def test_when_the_local_copy_cannot_answer_the_clone_decides(env: Env, db: Session) -> None:
    from gtaf_factory.orchestrator.local_copies.layout import confined_rmtree

    runner = FakeRunner()
    service, _ = shots_service(env, db, runner)
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "pages/about.tsx", "// color=red\nabout\n")
    copies.close()
    confined_rmtree(layout_of(env).repo, env.root)  # the folder is gone; the remote still has it
    outcome = service.capture_iteration(wf.workflow_id, 1)
    assert outcome.status == "done" and "compare" in runner.calls


# ----- the optional description ---------------------------------------------------------------


class FakeDescriber:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[list[Any]] = []
        self.fail = fail

    def describe(self, workflow_id: Any, pairs: list[Any], facts: dict[str, Any]) -> Any:
        self.calls.append(pairs)
        if self.fail:
            raise RuntimeError("model unreachable")
        from gtaf_factory.orchestrator.local_copies.shots.models import Description

        return [
            Description(route=p.route, viewport=p.viewport, summary="a red block") for p in pairs
        ], None


def with_describer(service: ShotService, describer: FakeDescriber) -> ShotService:
    service._describer = describer  # noqa: SLF001
    return service


def test_descriptions_are_requested_only_when_the_project_asks_for_them(
    env: Env, db: Session
) -> None:
    describer = FakeDescriber()
    off, _ = shots_service(env, db, FakeRunner(), PREVIEW)
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "pages/about.tsx", "// color=red\nabout\n")
    outcome = with_describer(off, describer).capture_iteration(wf.workflow_id, 1)
    assert describer.calls == [] and outcome.manifest.descriptions == []  # type: ignore[union-attr]


def test_a_description_is_stored_with_the_manifest_when_enabled(env: Env, db: Session) -> None:
    describer = FakeDescriber()
    config = PreviewConfig(install="npm ci", viewports=[[375, 812], [1280, 800]], describe=True)
    service, _ = shots_service(env, db, FakeRunner(), config)
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "pages/about.tsx", "// color=red\nabout\n")
    outcome = with_describer(service, describer).capture_iteration(wf.workflow_id, 1)
    (pairs,) = describer.calls  # one call for the iteration
    assert sorted((p.route, p.viewport) for p in pairs) == [
        ("/about", "desktop"),
        ("/about", "mobile"),
    ]
    assert all(p.before and p.after and p.changed_ratio for p in pairs)
    manifest = manifest_of(outcome)
    assert [d.summary for d in manifest.descriptions] == ["a red block", "a red block"]
    assert manifest.description_note is None


def test_a_failing_description_never_fails_the_capture(env: Env, db: Session) -> None:
    config = PreviewConfig(install="npm ci", describe=True)
    service, _ = shots_service(env, db, FakeRunner(), config)
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "pages/about.tsx", "// color=red\nabout\n")
    outcome = with_describer(service, FakeDescriber(fail=True)).capture_iteration(wf.workflow_id, 1)
    assert outcome.status == "done"
    note = outcome.manifest.description_note  # type: ignore[union-attr]
    assert note is not None and "unavailable" in note and "model unreachable" in note


def test_only_compared_pages_are_described(env: Env, db: Session) -> None:
    describer = FakeDescriber()
    config = PreviewConfig(install="npm ci", viewports=[[375, 812]], describe=True)
    service, _ = shots_service(env, db, FakeRunner(), config)
    copies, wf, base = start(env, db)
    sync(env, copies, wf, base, 1, "pages/contact.tsx", "// color=green\ncontact\n")  # a new page
    with_describer(service, describer).capture_iteration(wf.workflow_id, 1)
    assert describer.calls == []  # nothing to compare, so nothing to describe
