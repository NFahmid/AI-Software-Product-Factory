"""The seams between the modules, observed on the real stack: file ownership after the
container writes, the read-only .git mount, the disk watchdog and junk files."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from gtaf_factory.engineering.composition import build_components
from gtaf_factory.sandbox import SandboxSettings, SandboxSpec
from gtaf_factory.sandbox.integrity import workspace_size_exceeds
from tests.e2e.conftest import RunFn, make_request
from tests.e2e.helpers.modifiers import scripted
from tests.e2e.test_secret_isolation import force_rmtree

pytestmark = pytest.mark.e2e


def allow_any_command(argv: list[str]) -> None:
    """Explicit validator for probing the container itself (it replaces the policy check)."""


def tree_entries(root: Path) -> list[Path]:
    found: list[Path] = []
    for current, dirs, files in os.walk(root):
        found += [Path(current) / name for name in (*dirs, *files)]
    return found


# ----- 1. file ownership ------------------------------------------------------------------


def test_the_host_can_modify_and_delete_everything_the_container_wrote(
    components, run_pipeline: RunFn, record_property
):
    result = run_pipeline(keep_workspace=True)
    ws_path = components.workspaces.root / result.workflow_id / result.run_id
    repo = ws_path / "repo"
    try:
        assert result.verdict == "PASS"
        entries = tree_entries(repo)
        assert entries
        owners = set()
        for path in entries:
            info = path.lstat()
            owners.add(getattr(info, "st_uid", "n/a"))
            if stat.S_ISREG(info.st_mode) and ".git" not in path.relative_to(repo).parts:
                # modify in place (what the host would do next) and read back
                with path.open("ab") as handle:
                    handle.write(b"")
                assert os.access(path, os.R_OK | os.W_OK)
        if sys.platform.startswith("linux"):
            assert owners == {os.getuid()}, "the container wrote files owned by another uid"
        record_property("observed_owners", sorted(map(str, owners)))
        record_property("platform", sys.platform)

        # the container's own write (test_app.py) is readable and was committed
        assert (repo / "test_app.py").read_text(encoding="utf-8").rstrip().endswith("== []")

        # deletion needs no chmod and no root: only git's read-only object files may resist
        needed_chmod: list[str] = []

        def onexc(func, p, _exc):
            needed_chmod.append(Path(p).relative_to(ws_path).as_posix())
            Path(p).chmod(stat.S_IWRITE)
            func(p)

        import shutil

        shutil.rmtree(ws_path, onexc=onexc)
        outside_git = [p for p in needed_chmod if "/.git/" not in f"/{p}/"]
        assert outside_git == [], f"files outside .git could not be deleted as-is: {outside_git}"
        record_property("needed_chmod_inside_git", len(needed_chmod))
    finally:
        force_rmtree(ws_path)


# ----- 2. the read-only .git mount --------------------------------------------------------


def test_container_can_read_and_test_the_repo_but_cannot_write_to_git(components):
    ws = components.workspaces.create("e2e-gitro", "run-gitro")
    try:
        components.gitlab.verify_repository("e2e-gitro")
        components.gitlab.clone_repository(ws)
        components.gitlab.checkout_base_branch(ws)
        head_file = ws.repo_path / ".git" / "HEAD"
        head_before = head_file.read_text()
        sha_before = components.gitlab.get_diff(ws, max_bytes=1024).head_sha

        def run(command: list[str], name: str):
            return components.runner.run(
                SandboxSpec(
                    workflow_id="e2e-gitro",
                    run_id=name,
                    workspace_path=ws.repo_path,
                    command=command,
                    env={"PYTHONDONTWRITEBYTECODE": "1"},
                    git_read_only=True,
                    command_validator=allow_any_command,
                )
            )

        tests = run(["pytest", "-q", "-p", "no:cacheprovider"], "pytest")
        assert tests.status.value == "COMPLETED", tests.stdout + tests.stderr
        assert tests.git_read_only is True

        log = run(["git", "log", "-1", "--oneline"], "log")
        assert log.status.value == "COMPLETED" and log.stdout.strip()

        commit = run(
            ["git", "-c", "user.name=x", "-c", "user.email=x@example.invalid",
             "commit", "--allow-empty", "-m", "must fail"],
            "commit",
        )  # fmt: skip
        assert commit.status.value == "FAILED"
        assert (
            "read-only" in (commit.stdout + commit.stderr).lower()
            or "unable" in (commit.stdout + commit.stderr).lower()
        )
        assert head_file.read_text() == head_before
        assert components.gitlab.get_diff(ws, max_bytes=1024).head_sha == sha_before
    finally:
        ws.cleanup()


# ----- 3. disk watchdog counts .git and does not trip on a normal clone --------------------


def test_the_workspace_limit_counts_git_and_a_normal_clone_stays_far_below_it(
    components, run_pipeline: RunFn, prerequisites
):
    ws = components.workspaces.create("e2e-size", "run-size")
    try:
        components.gitlab.verify_repository("e2e-size")
        components.gitlab.clone_repository(ws)
        repo = ws.repo_path
        limit = components.runner.policy.max_workspace_bytes
        exceeded, total = workspace_size_exceeds(repo, limit)
        git_bytes = sum(p.lstat().st_size for p in tree_entries(repo / ".git") if p.is_file())
        assert git_bytes > 0
        assert not exceeded and total < limit / 100  # a normal clone is tiny compared to the limit
        # .git is part of the total: a limit below its size already counts as exceeded
        assert workspace_size_exceeds(repo, git_bytes - 1)[0] is True
    finally:
        ws.cleanup()


def test_the_watchdog_stops_a_run_that_fills_the_workspace_and_the_container_is_removed(
    prerequisites, probe, run_pipeline: RunFn
):
    # Tight enough to trip on a 5 MiB write, loose enough for the normal clone and tests.
    tight = SandboxSettings(
        factory_workspace_root=prerequisites.settings.factory_workspace_root,
        sandbox_max_workspace_bytes=3 * 1024 * 1024,
        sandbox_watchdog_interval_seconds=0.5,
    )
    normal = build_components(settings=prerequisites.settings, sandbox_settings=tight)
    ok = run_pipeline(via=normal)
    assert ok.verdict == "PASS", (ok.failed_step, ok.error_message)  # the clone does not trip it

    filler = build_components(
        settings=prerequisites.settings,
        sandbox_settings=tight,
        modifier=scripted("open('filler.bin', 'wb').write(bytes(5 * 1024 * 1024))"),
    )
    base_before = probe.branch_sha("main")
    result = run_pipeline(via=filler)
    assert result.failed_step == "sandbox_modify"
    assert result.error_category == "DISK_LIMIT_EXCEEDED"
    assert result.sandbox_runs[0].status == "DISK_LIMIT_EXCEEDED"
    assert result.sandbox_runs[0].container_removed is True
    assert result.pushed is False and probe.branch_sha("main") == base_before


# ----- 4. junk files ----------------------------------------------------------------------


def test_caches_written_by_the_container_are_never_committed(run_pipeline: RunFn, components):
    # No ``-p no:cacheprovider`` and bytecode writing switched back on: pytest and Python
    # both try to litter the workspace. The host-side exclude keeps it out of the commit.
    result = run_pipeline(
        validation_command=["pytest", "-q", "-rA"],
    )
    assert result.verdict == "PASS", (result.failed_step, result.error_message)
    assert [f.path for f in result.diff.files] == ["test_app.py"]


# ----- 5. git is never run inside the container -------------------------------------------


def test_pipeline_sandbox_commands_are_only_python_and_pytest(run_pipeline: RunFn, components):
    result = run_pipeline()
    started = [e for e in components.sink.snapshot() if e.event_type == "sandbox.started"]
    assert [e.metadata["command"] for e in started] == ["python3", "pytest"]
    assert all(e.metadata["git_read_only"] is True for e in started)
    assert all(e.metadata["network_mode"] == "none" for e in started)
    assert result.verdict == "PASS"


def test_the_smoke_story_ids_are_us9(story_id):
    assert make_request(story_id).story_id.startswith("US-9")
    assert subprocess.run([sys.executable, "-c", "print(1)"], capture_output=True).returncode == 0
