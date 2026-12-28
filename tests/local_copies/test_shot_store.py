"""Reading screenshots back, serving what the manifest names, and tidying the cache."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models import LocalCopyVersion
from gtaf_factory.orchestrator.local_copies.layout import CopyLayout, copy_folder_name
from gtaf_factory.orchestrator.local_copies.shots.models import Manifest, ShotEntry
from gtaf_factory.orchestrator.local_copies.shots.store import (
    CACHE_DIR,
    prune_cache,
    read_manifest,
    shot_file,
    shots_dir,
)
from tests.local_copies.conftest import make_workflow
from tests.local_copies.support import BRANCH, Env

KEY = "0123456789abcdef"
PNG = bytes([0x89]) + b"PNG" + bytes([13, 10, 26, 10]) + b"data"


def write_shots(layout: CopyLayout, workflow_id, iteration: int = 1, *, names=None) -> Manifest:  # type: ignore[no-untyped-def]
    names = names or [
        f"{KEY}-375x812-before.png",
        f"{KEY}-375x812-after.png",
        f"{KEY}-375x812-diff.png",
    ]
    folder = shots_dir(layout, workflow_id, iteration)
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_bytes(PNG)
    manifest = Manifest(
        iteration=iteration,
        baseline_sha="b" * 40,
        commit_sha="c" * 40,
        created_at="2026-10-19T12:00:00+00:00",
        status="done",
        entries=[
            ShotEntry(
                route="/about",
                route_hash=KEY,
                kind="changed",
                viewport=[375, 812],
                state="compared",
                before=names[0],
                after=names[1],
                diff=names[2],
                changed_ratio=0.25,
            )
        ],
    )
    (folder / "manifest.json").write_text(manifest.model_dump_json(), encoding="utf-8")
    return manifest


@pytest.fixture
def layout(tmp_path: Path) -> CopyLayout:
    return CopyLayout(tmp_path / "copies", "proj--main-0a1b2c3d")


def test_the_manifest_is_read_back_and_validated(layout: CopyLayout) -> None:
    written = write_shots(layout, "wf-1")
    assert read_manifest(layout, "wf-1", 1) == written
    assert read_manifest(layout, "wf-1", 2) is None
    assert read_manifest(layout, "wf-other", 1) is None


@pytest.mark.parametrize(
    "bad",
    [
        "not json",
        "[]",
        json.dumps({"schema_version": "other/9", "iteration": 1}),
        json.dumps({"iteration": 1, "commit_sha": "c", "created_at": "x", "status": "weird"}),
    ],
)
def test_an_unreadable_or_foreign_manifest_is_no_manifest(layout: CopyLayout, bad: str) -> None:
    write_shots(layout, "wf-1")
    (shots_dir(layout, "wf-1", 1) / "manifest.json").write_text(bad, encoding="utf-8")
    assert read_manifest(layout, "wf-1", 1) is None


def test_a_manifest_naming_a_path_instead_of_a_screenshot_is_refused(layout: CopyLayout) -> None:
    write_shots(layout, "wf-1")
    path = shots_dir(layout, "wf-1", 1) / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["entries"][0]["after"] = "../../../secret.png"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert read_manifest(layout, "wf-1", 1) is None


def test_only_files_the_manifest_names_are_served(layout: CopyLayout) -> None:
    write_shots(layout, "wf-1")
    name = f"{KEY}-375x812-after.png"
    assert shot_file(layout, "wf-1", 1, name) == PNG
    stray = f"{KEY}-375x812-other.png"
    assert shot_file(layout, "wf-1", 1, stray) is None
    (shots_dir(layout, "wf-1", 1) / "fedcba9876543210-375x812-after.png").write_bytes(PNG)
    assert shot_file(layout, "wf-1", 1, "fedcba9876543210-375x812-after.png") is None  # not listed
    for bad in ("manifest.json", "../manifest.json", "", f"{KEY}-375x812-after.png/", "x.png"):
        assert shot_file(layout, "wf-1", 1, bad) is None


def test_a_named_file_that_is_missing_or_too_large_is_not_served(
    layout: CopyLayout, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_shots(layout, "wf-1")
    name = f"{KEY}-375x812-after.png"
    (shots_dir(layout, "wf-1", 1) / name).unlink()
    assert shot_file(layout, "wf-1", 1, name) is None
    write_shots(layout, "wf-1")
    monkeypatch.setattr("gtaf_factory.orchestrator.local_copies.shots.store.MAX_SERVED_BYTES", 3)
    assert shot_file(layout, "wf-1", 1, name) is None


@pytest.mark.skipif(os.name == "nt", reason="creating symlinks needs elevation on Windows")
def test_a_symlinked_screenshot_is_not_served(layout: CopyLayout, tmp_path: Path) -> None:
    write_shots(layout, "wf-1")
    name = f"{KEY}-375x812-after.png"
    target = tmp_path / "secret.png"
    target.write_bytes(b"secret")
    link = shots_dir(layout, "wf-1", 1) / name
    link.unlink()
    os.symlink(target, link)
    assert shot_file(layout, "wf-1", 1, name) is None


# ----- the cache ------------------------------------------------------------------------------


def test_pruning_keeps_the_baselines_in_use_and_removes_the_rest(layout: CopyLayout) -> None:
    cache = layout.path / CACHE_DIR
    for baseline in ("a" * 40, "b" * 40, "c" * 40):
        (cache / baseline).mkdir(parents=True)
        (cache / baseline / "x.png").write_bytes(PNG)
    (cache / "stray.txt").write_text("not a folder")
    assert prune_cache(layout, {"b" * 40}) == 2
    assert sorted(p.name for p in cache.iterdir()) == ["b" * 40, "stray.txt"]
    assert prune_cache(layout, set()) == 1 and sorted(p.name for p in cache.iterdir()) == [
        "stray.txt"
    ]
    assert prune_cache(CopyLayout(layout.root, "nothing"), set()) == 0


# ----- through the service --------------------------------------------------------------------


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def two_versions(env: Env, db: Session):  # type: ignore[no-untyped-def]
    """Two workflows in one copy with different baselines, each with screenshots and a cache."""
    service = env.service(db)
    versions = []
    for index, branch in enumerate((BRANCH, "ai-factory/US-002-b")):
        wf = make_workflow(db)
        base = env.remote_sha("main")
        service.prepare(wf.workflow_id, env.identity, env.gitlab)
        sha = env.push_commit(branch, f"f{index}.txt")
        service.sync_iteration(
            wf.workflow_id,
            env.run(1, sha, base, branch=branch, story_id=f"US-00{index + 1}"),
            env.gitlab,
        )
        service.close()
        i = env.identity
        layout = CopyLayout(env.root, copy_folder_name(i.gitlab_url, i.project_path, i.base_branch))
        write_shots(layout, wf.workflow_id)
        (layout.path / CACHE_DIR / base).mkdir(parents=True, exist_ok=True)
        (layout.path / CACHE_DIR / base / "x.png").write_bytes(PNG)
        versions.append((wf, base))
        env.push_commit("main", f"moved-{index}.txt")  # the base moves: the next baseline differs
    return service, layout, versions


def test_deleting_a_version_removes_its_screenshots_and_unused_cache_only(
    env: Env, db: Session
) -> None:
    service, layout, ((first, base1), (second, base2)) = two_versions(env, db)
    assert base1 != base2
    for wf in (first, second):
        service.decide_version(wf.workflow_id, save=True, actor="a@b.c")
    version = db.scalars(
        select(LocalCopyVersion).where(LocalCopyVersion.workflow_id == first.workflow_id)
    ).one()
    service.delete_version(version.version_id, actor="a@b.c")
    assert not shots_dir(layout, first.workflow_id, 1).exists()
    assert shots_dir(layout, second.workflow_id, 1).exists()  # the other version keeps its shots
    cache = sorted(p.name for p in (layout.path / CACHE_DIR).iterdir())
    assert cache == [base2]  # the first baseline is unused now; the second is still needed


def test_discarding_a_version_prunes_the_same_way(env: Env, db: Session) -> None:
    service, layout, ((first, base1), (second, base2)) = two_versions(env, db)
    service.decide_version(second.workflow_id, save=False, actor="a@b.c")
    assert not shots_dir(layout, second.workflow_id, 1).exists()
    assert sorted(p.name for p in (layout.path / CACHE_DIR).iterdir()) == [base1]


def test_screenshots_that_vanish_from_the_folder_are_marked_not_dropped(
    env: Env, db: Session
) -> None:
    service, layout, ((wf, _), _) = two_versions(env, db)
    service.record_shots(
        wf.workflow_id, 1, {"status": "done", "reason": None, "routes": 1, "captured": 1}
    )
    service.list_copies()  # reconcile: the manifest is there, nothing changes
    version = db.scalars(
        select(LocalCopyVersion).where(LocalCopyVersion.workflow_id == wf.workflow_id)
    ).one()
    assert version.iterations[0]["shots"]["status"] == "done"
    (shots_dir(layout, wf.workflow_id, 1) / "manifest.json").unlink()
    service.list_copies()
    db.expire_all()
    shots = (
        db.scalars(select(LocalCopyVersion).where(LocalCopyVersion.workflow_id == wf.workflow_id))
        .one()
        .iterations[0]["shots"]
    )
    assert shots["status"] == "failed" and "missing" in shots["reason"] and shots["captured"] == 0


def test_recording_shots_keeps_the_other_iterations_and_the_version_file(
    env: Env, db: Session
) -> None:
    service, layout, ((wf, _), _) = two_versions(env, db)
    service.record_shots(wf.workflow_id, 1, {"status": "failed", "reason": "boom"})
    version = db.scalars(
        select(LocalCopyVersion).where(LocalCopyVersion.workflow_id == wf.workflow_id)
    ).one()
    assert [i["iteration"] for i in version.iterations] == [1]
    assert version.iterations[0]["shots"] == {"status": "failed", "reason": "boom"}
    record = layout.version_dir(str(wf.workflow_id)) / "version.json"
    assert "boom" in record.read_text(encoding="utf-8")
    service.record_shots(wf.workflow_id, 9, {"status": "done"})  # an iteration that is not there
    service.record_shots(make_workflow(db).workflow_id, 1, {"status": "done"})  # no version at all
