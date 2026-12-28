"""When the preview installs a project's dependencies and when it takes them as installed."""

from __future__ import annotations

from pathlib import Path

from gtaf_factory.orchestrator.ui_check.preview import install_dependencies
from gtaf_factory.sandbox.models import SandboxSpec
from gtaf_factory.sandbox.policies import NetworkMode
from gtaf_factory.validation_engine.config import PreviewConfig
from tests.validation_engine.support import sandbox_result

CONFIG = PreviewConfig(start="npm run start")


class Runner:
    """Stands in for the sandbox: notes each run and whether ``node_modules`` was out of the way."""

    def __init__(self) -> None:
        self.runs: list[tuple[SandboxSpec, bool]] = []

    def run(self, spec: SandboxSpec, *, context: str = "validation"):
        self.runs.append((spec, (spec.workspace_path / "node_modules").exists()))
        return sandbox_result()


def install(repo: Path) -> tuple[str | None, Runner]:
    runner = Runner()
    return install_dependencies(runner, "preview", repo, CONFIG, "wf"), runner


def test_a_project_without_dependencies_is_installed_through_the_proxy(tmp_path: Path) -> None:
    failure, runner = install(tmp_path)

    assert failure is None
    ((spec, _),) = runner.runs
    assert spec.command == CONFIG.install_argv and spec.network_mode is NetworkMode.PROXY


def test_an_empty_folder_left_by_a_mounted_volume_is_not_an_install(tmp_path: Path) -> None:
    """The checks install onto a Docker volume; on the host only its empty mount point remains,
    and the preview used to start the server with nothing installed."""
    (tmp_path / "node_modules").mkdir()

    failure, runner = install(tmp_path)

    assert failure is None
    ((_, was_there),) = runner.runs
    assert not was_there  # the install makes its own folder, one it may write


def test_installed_dependencies_are_used_as_they_are(tmp_path: Path) -> None:
    (tmp_path / "node_modules" / "next").mkdir(parents=True)

    failure, runner = install(tmp_path)

    assert failure is None and runner.runs == []
    assert (tmp_path / "node_modules" / "next").is_dir()


def test_an_empty_link_is_reported_and_left_alone(tmp_path: Path) -> None:
    target, repo = tmp_path / "elsewhere", tmp_path / "repo"
    target.mkdir()
    repo.mkdir()
    (repo / "node_modules").symlink_to(target, target_is_directory=True)

    failure, runner = install(repo)

    assert failure is not None and "node_modules cannot be used" in failure
    assert runner.runs == [] and target.is_dir() and (repo / "node_modules").is_symlink()
