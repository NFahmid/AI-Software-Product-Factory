"""Dependency folders on Docker volumes: which folders, how a volume is prepared, what may be
mounted, and that volumes of deleted workspaces go."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from gtaf_factory.sandbox.deps import (
    DependencyVolumes,
    dependency_mounts,
    prime_command,
    prune_orphans,
    workspace_key,
)
from gtaf_factory.sandbox.mounts import DEPS_VOLUME_RE
from gtaf_factory.stacks import get_registry


def write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def dirs() -> list[Any]:
    return [d for t in get_registry().toolchains.values() for d in t.dependency_dirs]


def test_node_modules_next_to_each_package_json_and_pydeps_for_a_python_project(
    tmp_path: Path,
) -> None:
    root = write(
        tmp_path,
        {
            "frontend/package.json": "{}",
            "backend/package.json": "{}",
            "backend/requirements.txt": "django\n",
            "frontend/node_modules/x/package.json": "{}",  # never looked into
        },
    )

    mounts = dependency_mounts(root, dirs())

    assert sorted(m.relative for m in mounts) == [
        ".pydeps",
        "backend/node_modules",
        "frontend/node_modules",
    ]
    key = workspace_key(root)
    assert all(m.volume.startswith(f"ai-factory-deps-{key}-") for m in mounts)
    assert all(DEPS_VOLUME_RE.fullmatch(m.volume) for m in mounts)


def test_a_repository_without_such_projects_gets_no_volumes(tmp_path: Path) -> None:
    root = write(tmp_path, {"main.go": "package main\n"})

    assert dependency_mounts(root, dirs()) == []


def test_two_workspaces_never_share_a_volume(tmp_path: Path) -> None:
    a = write(tmp_path / "a", {"package.json": "{}"})
    b = write(tmp_path / "b", {"package.json": "{}"})

    assert dependency_mounts(a, dirs())[0].volume != dependency_mounts(b, dirs())[0].volume


def test_a_volume_is_primed_offline_unprivileged_and_labelled_with_its_workspace() -> None:
    argv = prime_command("img:1", "ai-factory-deps-x", "/cache/packages", "abcd")

    assert argv[:3] == ["docker", "run", "--rm"]
    assert "--network" in argv and argv[argv.index("--network") + 1] == "none"
    assert argv[argv.index("--user") + 1] == "10001:10001"
    assert "--read-only" in argv and "ALL" in argv
    mount = argv[argv.index("--mount") + 1]
    assert "volume-label=ai-factory.deps=true" in mount
    assert "volume-label=ai-factory.deps.workspace=abcd" in mount
    assert argv[-2:] == ["1777", "/cache/packages"]


class FakeRun:
    def __init__(self, *, exists: bool = False, prime_exit: int = 0, listed: str = "") -> None:
        self.exists, self.prime_exit, self.listed = exists, prime_exit, listed
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        if argv[1:3] == ["volume", "inspect"]:
            return subprocess.CompletedProcess(argv, 0 if self.exists else 1, "", "")
        if argv[1:3] == ["volume", "ls"]:
            return subprocess.CompletedProcess(argv, 0, self.listed, "")
        if argv[1:3] == ["volume", "rm"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[1] == "run":
            return subprocess.CompletedProcess(argv, self.prime_exit, "", "boom")
        raise AssertionError(argv)


LABELS = {"ai-factory.sandbox.cache": "packages:/cache/packages:PIP_CACHE_DIR+NPM_CONFIG_CACHE"}


def test_a_missing_volume_is_primed_once_then_remembered(tmp_path: Path) -> None:
    root = write(tmp_path, {"package.json": "{}"})
    mounts = dependency_mounts(root, dirs())
    run = FakeRun()
    volumes = DependencyVolumes(run=run)

    assert volumes.ensure(root, mounts, "img:1", LABELS)
    assert volumes.ensure(root, mounts, "img:1", LABELS)

    primes = [c for c in run.calls if c[1] == "run"]
    assert len(primes) == 1 and "/cache/packages" in primes[0][-1]


def test_an_image_without_a_cache_folder_or_a_failed_prime_means_no_volumes(
    tmp_path: Path,
) -> None:
    root = write(tmp_path, {"package.json": "{}"})
    mounts = dependency_mounts(root, dirs())

    assert not DependencyVolumes(run=FakeRun()).ensure(root, mounts, "img:1", {})
    assert not DependencyVolumes(run=FakeRun(prime_exit=1)).ensure(root, mounts, "img:1", LABELS)


def test_volumes_of_deleted_workspaces_are_removed_and_live_ones_kept(tmp_path: Path) -> None:
    live = tmp_path / "live"
    live.mkdir()
    gone = tmp_path / "gone"
    name_live = "ai-factory-deps-" + "a" * 16 + "-node-modules"
    name_gone = "ai-factory-deps-" + "b" * 16 + "-node-modules"
    listed = (
        f"{name_live} {str(live).encode().hex()}\n"
        f"{name_gone} {str(gone).encode().hex()}\n"
        "someone-elses-volume 00\n"
    )
    run = FakeRun(listed=listed)

    removed = prune_orphans(run=run)

    assert removed == [name_gone]
    assert [c for c in run.calls if c[1:3] == ["volume", "rm"]] == [
        ["docker", "volume", "rm", name_gone]
    ]
