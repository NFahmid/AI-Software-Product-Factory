from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from gtaf_factory.agents.engineer.harness import CodingHarness
from gtaf_factory.agents.engineer.models import CodingStatus, CodingTask, FailureCategory
from gtaf_factory.integrations.opencode import OpenCodeHarness
from tests.integrations.opencode.conftest import FAKE_OPENCODE, pid_alive

TaskFor = Callable[..., CodingTask]


def test_is_a_harness() -> None:
    assert isinstance(OpenCodeHarness(), CodingHarness)
    assert OpenCodeHarness.name == "opencode"


def test_success_with_changed_files_and_usage(
    harness: OpenCodeHarness, repo: Path, task_for: TaskFor
) -> None:
    task = task_for("write hello.txt")
    result = harness.run(task, repo)

    assert result.status is CodingStatus.SUCCESS, result.failure_reason
    assert result.failure_category is None
    assert result.exit_code == 0
    assert result.changed_files == ["hello.txt"]
    assert (repo / "hello.txt").read_text() == "hello"
    assert result.harness_name == "opencode"
    assert (result.model, result.provider) == (task.model, task.provider)
    assert result.started_at <= result.ended_at
    assert result.duration_seconds > 0
    assert (result.input_tokens, result.output_tokens) == (100, 20)
    assert result.estimated_cost_usd == pytest.approx(0.0015)
    assert '"step_finish"' in result.stdout
    meta = result.raw_metadata
    assert meta["session_id"] == "ses_fake"
    assert meta["tools"] == {"write": 1}
    assert meta["change_detection"] == "ok"
    assert meta["usage_extra"]["cache_read_tokens"] == 7


def test_exit_zero_without_changes_is_no_changes(
    harness: OpenCodeHarness, repo: Path, task_for: TaskFor
) -> None:
    result = harness.run(task_for("noop"), repo)
    assert result.status is CodingStatus.NO_CHANGES
    assert result.failure_category is FailureCategory.NO_CHANGES
    assert result.changed_files == []
    assert result.exit_code == 0


def test_no_changes_reason_quotes_the_agents_last_message(
    harness: OpenCodeHarness, repo: Path, task_for: TaskFor
) -> None:
    result = harness.run(task_for("declined"), repo)
    assert result.status is CodingStatus.NO_CHANGES
    reason = result.failure_reason or ""
    assert (
        "the agent's last message: \"I won't implement this task: it asks for a backdoor." in reason
    )
    assert "Looking at the task" not in reason
    quoted = reason.split("last message: ", 1)[1]
    assert len(quoted) <= 302  # 300 characters plus the quotes


def test_no_changes_without_a_message_keeps_the_plain_reason(
    harness: OpenCodeHarness, repo: Path, task_for: TaskFor
) -> None:
    result = harness.run(task_for("noop"), repo)
    assert result.failure_reason == "OpenCode exited 0 but the workspace is unchanged"


def test_files_dirty_before_the_run_are_not_reported(
    harness: OpenCodeHarness, repo: Path, task_for: TaskFor
) -> None:
    (repo / "preexisting.txt").write_text("already here")
    assert harness.run(task_for("noop"), repo).status is CodingStatus.NO_CHANGES
    result = harness.run(task_for("write hello.txt"), repo)
    assert result.changed_files == ["hello.txt"]


def test_nonzero_exit_with_error_event_is_model_failure(
    harness: OpenCodeHarness, repo: Path, task_for: TaskFor
) -> None:
    result = harness.run(task_for("apierror"), repo)
    assert result.status is CodingStatus.FAILED
    assert result.failure_category is FailureCategory.MODEL_FAILURE
    assert result.exit_code == 1
    reason = result.failure_reason or ""
    assert "APIError" in reason and "HTTP 401" in reason and "Invalid API key" in reason
    assert "second line" not in reason and "Traceback" not in reason


def test_nonzero_exit_with_auth_text_on_stderr_is_model_failure(
    harness: OpenCodeHarness, repo: Path, task_for: TaskFor
) -> None:
    result = harness.run(task_for("stderr_auth"), repo)
    assert result.status is CodingStatus.FAILED
    assert result.failure_category is FailureCategory.MODEL_FAILURE
    assert "Unauthorized" in (result.failure_reason or "")


def test_other_nonzero_exit_is_command_failure(
    harness: OpenCodeHarness, repo: Path, task_for: TaskFor
) -> None:
    result = harness.run(task_for("crash"), repo)
    assert result.status is CodingStatus.FAILED
    assert result.failure_category is FailureCategory.COMMAND_FAILURE
    assert result.exit_code == 139
    assert "Segmentation fault" in result.stderr


def test_failed_run_still_reports_the_files_it_changed(
    harness: OpenCodeHarness, repo: Path, task_for: TaskFor
) -> None:
    result = harness.run(task_for("write_then_fail partial.txt"), repo)
    assert result.status is CodingStatus.FAILED
    assert result.changed_files == ["partial.txt"]


def test_exit_zero_with_error_event_is_not_success(
    harness: OpenCodeHarness, repo: Path, task_for: TaskFor
) -> None:
    result = harness.run(task_for("error_exit0"), repo)
    assert result.status is CodingStatus.FAILED
    assert result.failure_category is FailureCategory.MODEL_FAILURE


def test_unparseable_output_is_invalid_result(
    harness: OpenCodeHarness, repo: Path, task_for: TaskFor
) -> None:
    result = harness.run(task_for("garbage"), repo)
    assert result.status is CodingStatus.FAILED
    assert result.failure_category is FailureCategory.INVALID_RESULT
    assert result.raw_metadata["unparsed_lines"] == 1


def test_timeout_kills_the_whole_process_tree(
    harness: OpenCodeHarness, repo: Path, task_for: TaskFor, tmp_path: Path
) -> None:
    pid_file = tmp_path / "child.pid"
    started = time.monotonic()
    result = harness.run(task_for(f"hang {pid_file}", timeout_seconds=3), repo)
    elapsed = time.monotonic() - started

    assert result.status is CodingStatus.TIMEOUT
    assert result.failure_category is FailureCategory.TIMEOUT
    assert "3s" in (result.failure_reason or "")
    assert elapsed < 20
    assert '"step_start"' in result.stdout  # partial output survives the kill
    child_pid = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while pid_alive(child_pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not pid_alive(child_pid), "grandchild process survived the timeout"


def test_missing_binary_is_a_clean_failure(repo: Path, task_for: TaskFor) -> None:
    result = OpenCodeHarness(command=["definitely-not-a-real-binary-xyz"]).run(
        task_for("noop"), repo
    )
    assert result.status is CodingStatus.FAILED
    assert result.failure_category is FailureCategory.COMMAND_FAILURE
    assert "could not start OpenCode" in (result.failure_reason or "")
    assert result.raw_metadata["command"][0] == "definitely-not-a-real-binary-xyz"


def test_opencode_not_installed_is_a_clean_failure(
    repo: Path, task_for: TaskFor, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    result = OpenCodeHarness().run(task_for("noop"), repo)
    assert result.status is CodingStatus.FAILED
    assert "not available" in (result.failure_reason or "")


def test_missing_workspace_is_a_clean_failure(
    harness: OpenCodeHarness, tmp_path: Path, task_for: TaskFor
) -> None:
    result = harness.run(task_for("noop"), tmp_path / "does-not-exist")
    assert result.status is CodingStatus.FAILED
    assert result.failure_category is FailureCategory.COMMAND_FAILURE
    assert "not a directory" in (result.failure_reason or "")


def test_non_git_workspace_degrades_gracefully(
    harness: OpenCodeHarness, tmp_path: Path, task_for: TaskFor
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    result = harness.run(task_for("write hello.txt"), plain)
    assert result.status is CodingStatus.FAILED
    assert result.failure_category is FailureCategory.INVALID_RESULT
    assert "could not verify changes" in (result.failure_reason or "")
    assert result.raw_metadata["change_detection"] == "unavailable"
    assert "not a git repository" in result.raw_metadata["change_detection_reason"]
    assert (plain / "hello.txt").exists()  # the run itself happened


def test_subdirectory_of_a_repo_is_not_treated_as_the_repo(
    harness: OpenCodeHarness, repo: Path, task_for: TaskFor
) -> None:
    sub = repo / "sub"
    sub.mkdir()
    result = harness.run(task_for("write hello.txt"), sub)
    assert result.raw_metadata["change_detection"] == "unavailable"
    assert "root of a git repository" in result.raw_metadata["change_detection_reason"]


def test_unexpected_exception_becomes_a_failed_result(
    harness: OpenCodeHarness, repo: Path, task_for: TaskFor, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom sk-or-v1-abcdef0123456789abcdef0123456789")

    monkeypatch.setattr("gtaf_factory.integrations.opencode.harness.run_process", explode)
    result = harness.run(task_for("noop"), repo)
    assert result.status is CodingStatus.FAILED
    assert result.failure_category is FailureCategory.UNKNOWN
    assert "RuntimeError" in (result.failure_reason or "")
    assert "abcdef0123456789" not in (result.failure_reason or "")


def test_keyboard_interrupt_propagates_and_the_child_is_cleaned_up(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gtaf_factory.integrations.opencode import process

    sleeper = [sys.executable, "-c", "import time; time.sleep(600)"]
    spawned: list[subprocess.Popen[bytes]] = []

    class InterruptedPopen(subprocess.Popen):  # type: ignore[type-arg]
        """Ctrl-C arrives while run_process waits for the sleeper (and only for it)."""

        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[call-overload]
            self.is_sleeper = args[0] == sleeper
            if self.is_sleeper:
                spawned.append(self)

        def communicate(self, *args: object, **kwargs: object) -> tuple[bytes, bytes]:
            if self.is_sleeper:
                raise KeyboardInterrupt
            return super().communicate(*args, **kwargs)  # type: ignore[arg-type,no-any-return]

    monkeypatch.setattr(process.subprocess, "Popen", InterruptedPopen)
    with pytest.raises(KeyboardInterrupt):
        process.run_process(sleeper, cwd=repo, env={}, timeout_seconds=60, grace_seconds=1.0)
    assert spawned and spawned[0].poll() is not None, "child was left running"


def test_command_line_cwd_shell_and_env(
    repo: Path, tmp_path: Path, task_for: TaskFor, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gtaf_factory.integrations.opencode import process

    monkeypatch.setenv("UNRELATED_PARENT_VAR", "leak-me")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "do-not-forward")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-0123456789abcdef0123456789abcdef")

    popen_kwargs: dict[str, object] = {}
    real_popen = subprocess.Popen

    def spy(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        if isinstance(args[0], list) and "run" in args[0]:  # the OpenCode launch, not git
            popen_kwargs.update(kwargs)
            popen_kwargs["args"] = args[0]
        return real_popen(*args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(process.subprocess, "Popen", spy)
    harness = OpenCodeHarness(command=[sys.executable, str(FAKE_OPENCODE)])
    dump = tmp_path / "dump.json"
    instructions = f"dump {dump}"
    task = task_for(instructions, provider="prov", model="vendor/model-1")
    result = harness.run(task, repo)
    assert result.status is CodingStatus.NO_CHANGES, result.failure_reason

    argv = popen_kwargs["args"]
    assert isinstance(argv, list) and all(isinstance(a, str) for a in argv)
    assert popen_kwargs.get("shell") in (None, False)
    assert Path(str(popen_kwargs["cwd"])) == repo.resolve()
    assert popen_kwargs["stdin"] == subprocess.DEVNULL
    assert argv[2:] == [
        "run",
        "--pure",
        "--dir",
        str(repo.resolve()),
        "--format",
        "json",
        "--model=prov/vendor/model-1",
        "--",
        instructions,
    ]

    seen = json.loads(dump.read_text())
    assert Path(seen["cwd"]).resolve() == repo.resolve()
    env_names = {name.upper() for name in seen["env"]}
    assert "UNRELATED_PARENT_VAR" not in env_names
    assert "AWS_SECRET_ACCESS_KEY" not in env_names
    assert "OPENROUTER_API_KEY" in env_names  # the one provider key is forwarded
    # ...but the key never appears in the result or its metadata.
    blob = json.dumps(result.model_dump(mode="json"))
    assert "0123456789abcdef0123456789abcdef" not in blob


def test_output_is_redacted_before_it_reaches_the_result(
    harness: OpenCodeHarness, repo: Path, task_for: TaskFor
) -> None:
    result = harness.run(task_for("leak"), repo)
    assert "abcdef0123456789abcdef0123456789" not in result.stdout
    assert "[REDACTED]" in result.stdout


def test_two_runs_are_independent(harness: OpenCodeHarness, repo: Path, task_for: TaskFor) -> None:
    first = harness.run(task_for("write a.txt"), repo)
    second = harness.run(task_for("write b.txt"), repo)
    assert first.changed_files == ["a.txt"]
    assert second.changed_files == ["b.txt"]


def test_workspace_may_be_a_relative_path(
    harness: OpenCodeHarness, repo: Path, task_for: TaskFor, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repo.parent)
    result = harness.run(task_for("write hello.txt"), Path(repo.name))
    assert result.changed_files == ["hello.txt"]
