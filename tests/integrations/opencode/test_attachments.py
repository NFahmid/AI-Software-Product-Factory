"""The files of a request on their way to the coding tool (no Docker, no model)."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic import ValidationError

from gtaf_factory.agents.engineer.models import (
    CodingAttachment,
    CodingStatus,
    CodingTask,
    FailureCategory,
)
from gtaf_factory.integrations.opencode import OpenCodeHarness
from gtaf_factory.integrations.opencode.runtime import (
    ATTACHMENTS_DIR,
    INSTRUCTIONS_DIR,
    SandboxRuntime,
)
from gtaf_factory.sandbox import SandboxError, SandboxStatus
from gtaf_factory.sandbox.errors import SandboxFailureCategory
from tests.integrations.opencode.test_runtime import ENVIRON, RecordingRunner, make_task, repo

__all__ = ["repo"]  # the fixture

IMAGE = b"\x89PNG\r\n\x1a\n\x00\xff binary ending in space and newline \n"
NOTES = b"  leading and trailing space is part of the file  \n"


def attached(name: str, content: bytes) -> CodingAttachment:
    return CodingAttachment(
        filename=name, sha256=hashlib.sha256(content).hexdigest(), content=content
    )


FILES = [attached("home.png", IMAGE), attached("notes.md", NOTES)]


class Watching(RecordingRunner):
    """Also records the attachments as the container would find them."""

    seen: dict[str, bytes]

    def run(self, spec, *, context="validation"):  # noqa: ANN001, ANN201
        folder = self._repo / INSTRUCTIONS_DIR / ATTACHMENTS_DIR
        self.seen = {p.name: p.read_bytes() for p in folder.iterdir()} if folder.is_dir() else {}
        return super().run(spec, context=context)


def run(runner: RecordingRunner, task: CodingTask, workspace: Path):  # noqa: ANN201
    return OpenCodeHarness(runtime=SandboxRuntime(runner, environ=ENVIRON)).run(task, workspace)


def test_the_bytes_travel_with_the_task_but_are_never_dumped() -> None:
    task = make_task(attachments=FILES)

    assert [a.content for a in task.attachments] == [IMAGE, NOTES]  # nothing stripped
    dumped = task.model_dump(mode="json")
    assert "attachments" not in dumped
    assert "leading and trailing" not in task.model_dump_json() + repr(task)


@pytest.mark.parametrize(
    "name", ["../x.png", "a/b.png", "-x.png", ".hidden", "a b.png", "", "x" * 121]
)
def test_only_a_bare_safe_name_is_accepted(name: str) -> None:
    with pytest.raises(ValidationError):
        attached(name, b"x")


def test_each_file_is_attached_to_the_session_after_the_task(repo: Path) -> None:
    runner = Watching(repo)

    result = run(runner, make_task(attachments=FILES), repo)

    argv = runner.specs[0].command
    named = [argv[i + 1] for i, part in enumerate(argv) if part == "--file"]
    assert [Path(p).name for p in named] == ["task.md", "home.png", "notes.md"]
    assert named[1] == f"/workspace/{INSTRUCTIONS_DIR}/{ATTACHMENTS_DIR}/home.png"
    assert argv.index("--") > max(i for i, part in enumerate(argv) if part == "--file")
    assert result.raw_metadata["command"] == argv


def test_the_copies_exist_only_while_the_tool_runs_and_git_never_sees_them(repo: Path) -> None:
    runner = Watching(repo)

    run(runner, make_task(attachments=FILES), repo)

    assert runner.seen == {"home.png": IMAGE, "notes.md": NOTES}
    assert INSTRUCTIONS_DIR not in runner.seen_status
    assert not (repo / INSTRUCTIONS_DIR).exists()


@pytest.mark.parametrize(
    "outcome",
    [
        {"status": SandboxStatus.TIMED_OUT},
        {"status": SandboxStatus.OOM_KILLED},
        {"error": SandboxError(SandboxFailureCategory.DOCKER_UNAVAILABLE, "docker is down")},
    ],
)
def test_the_copies_are_removed_however_the_run_ends(repo: Path, outcome: dict) -> None:
    runner = Watching(repo, **outcome)

    result = run(runner, make_task(attachments=FILES), repo)

    assert result.status is not CodingStatus.SUCCESS
    assert runner.seen and not (repo / INSTRUCTIONS_DIR).exists()


def test_a_task_without_files_is_launched_as_before(repo: Path) -> None:
    runner = Watching(repo)

    run(runner, make_task(), repo)

    assert runner.specs[0].command.count("--file") == 1 and runner.seen == {}


@pytest.mark.parametrize(
    "link", [INSTRUCTIONS_DIR, f"{INSTRUCTIONS_DIR}/{ATTACHMENTS_DIR}", "file"]
)
def test_a_link_planted_in_the_repository_is_never_written_through(
    repo: Path, tmp_path: Path, link: str
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim"
    victim.write_text("untouched", encoding="utf-8")
    if link == "file":
        (repo / INSTRUCTIONS_DIR / ATTACHMENTS_DIR).mkdir(parents=True)
        (repo / INSTRUCTIONS_DIR / ATTACHMENTS_DIR / "home.png").symlink_to(victim)
    else:
        path = repo / link
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(outside, target_is_directory=True)
    runner = Watching(repo)

    result = run(runner, make_task(attachments=FILES), repo)

    assert result.status is CodingStatus.FAILED
    assert result.failure_category is FailureCategory.COMMAND_FAILURE
    assert "is a link" in (result.failure_reason or "")
    assert runner.specs == []  # nothing was started
    assert victim.read_text(encoding="utf-8") == "untouched"
    assert sorted(p.name for p in outside.iterdir()) == ["victim"]


# ----- the host runtime ------------------------------------------------------------------


@pytest.fixture
def host_repo(tmp_path: Path) -> Path:
    from tests.integrations.opencode.conftest import init_repo

    return init_repo(tmp_path / "host")


def test_the_host_runtime_attaches_them_too(
    harness: OpenCodeHarness, host_repo: Path, task_for: Callable[..., CodingTask]
) -> None:
    result = harness.run(task_for("attached seen.txt", attachments=FILES), host_repo)

    assert result.status is CodingStatus.SUCCESS, result.failure_reason
    assert (host_repo / "seen.txt").read_text(encoding="utf-8").splitlines() == [
        f"{a.filename} {a.sha256}" for a in FILES
    ]
    assert result.changed_files == ["seen.txt"]
    assert not (host_repo / INSTRUCTIONS_DIR).exists()


def test_the_host_runtime_removes_them_when_the_tool_crashes(
    harness: OpenCodeHarness, host_repo: Path, task_for: Callable[..., CodingTask]
) -> None:
    result = harness.run(task_for("crash", attachments=FILES), host_repo)

    assert result.status is CodingStatus.FAILED
    assert not (host_repo / INSTRUCTIONS_DIR).exists() and result.changed_files == []
