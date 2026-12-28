"""Failure injection: whatever goes wrong, nothing partial is pushed and cleanup still runs."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from gtaf_factory.engineering.models import ChangeSpec
from gtaf_factory.engineering.secret_scan import scan_object
from gtaf_factory.integrations.gitlab.errors import AuthenticationFailedError
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from tests.engineering.conftest import (
    BareBackedApi,
    Env,
    argv_modifier,
    make_env,
    scripted,
)
from tests.integrations.gitlab.unit.conftest import ALL_TOKENS, git


def assert_nothing_pushed(env: Env, result, before: dict[str, str]) -> None:
    assert result.verdict == "FAIL"
    assert result.pushed is False
    assert env.remote_heads() == before
    assert "gitlab.push_branch" not in env.calls
    assert result.criteria.get("containers_removed") is not False
    assert result.criteria.get("workspace_removed") is not False
    assert env.workspace_dirs() == []
    assert not [a for a in result.leftover_artifacts if a.kind in {"branch", "merge_request"}]
    assert result.steps[-1].name == "cleanup"


def failed_audit(env: Env, step: str):
    return [
        e
        for e in env.sink.events
        if e.event_type == "pipeline.step_failed" and e.metadata.get("step") == step
    ]


# ----- the sandbox step ---------------------------------------------------------------------


def test_modify_command_failure_stops_before_commit(env: Env):
    before = env.remote_heads()
    result = env.run(modifier=scripted("raise SystemExit(3)"))
    assert result.failed_step == "sandbox_modify"
    assert result.error_category == "COMMAND_FAILED"
    assert_nothing_pushed(env, result, before)
    assert "gitlab.commit_changes" not in env.calls
    assert failed_audit(env, "sandbox_modify")[0].metadata["error_category"] == "COMMAND_FAILED"


def test_modify_timeout_stops_the_pipeline(env: Env):
    before = env.remote_heads()
    result = env.run(modifier=scripted("import time; time.sleep(60)"), sandbox_timeout_seconds=1)
    assert result.failed_step == "sandbox_modify"
    assert result.error_category == "TIMEOUT"
    assert result.sandbox_runs[0].status == "TIMED_OUT"
    assert result.sandbox_runs[0].container_removed is True
    assert_nothing_pushed(env, result, before)
    assert "gitlab.commit_changes" not in env.calls


def test_a_change_that_produces_no_diff_is_no_changes_and_not_pushed(env: Env):
    before = env.remote_heads()
    result = env.run(modifier=scripted("pass"))
    assert result.failed_step == "commit"
    assert result.error_category == "NO_CHANGES"
    assert_nothing_pushed(env, result, before)
    assert "gitlab.push_branch" not in env.calls


@pytest.mark.parametrize(
    "argv",
    [
        ["curl", "https://example.com"],
        ["sudo", "ls"],
        ["git", "push", "origin", "HEAD:main"],
        ["docker", "ps"],
        ["bash", "-c", "true"],
    ],
    ids=["curl", "sudo", "git-push", "docker", "bash"],
)
def test_disallowed_commands_are_rejected_before_any_container_starts(env: Env, argv):
    before = env.remote_heads()
    result = env.run(modifier=argv_modifier(argv))
    assert result.failed_step == "sandbox_modify"
    assert result.error_category == "POLICY_VIOLATION"
    assert result.error_rule_id in {
        "command.denied_executable",
        "command.not_allowed",
        "command.denied_pattern",
        "command.git_subcommand",
    }
    assert env.runner.specs == []
    assert result.sandbox_runs == []
    assert_nothing_pushed(env, result, before)
    violation = [e for e in env.engine_events() if e.event_type == "policy.violation"]
    assert violation and violation[-1].metadata["rule_id"] == result.error_rule_id


# ----- integrity ----------------------------------------------------------------------------


def test_a_new_env_file_is_blocked_before_commit(env: Env):
    before = env.remote_heads()
    result = env.run(
        modifier=scripted("open('.env', 'w').write('API_KEY=not-a-real-secret' + chr(10))")
    )
    assert result.failed_step == "integrity_check"
    assert result.error_category == "POLICY_VIOLATION"
    assert any(f["path"] == ".env" for f in result.integrity.findings)
    assert_nothing_pushed(env, result, before)
    assert "gitlab.commit_changes" not in env.calls


def test_a_new_git_hook_is_flagged(env: Env):
    before = env.remote_heads()
    code = (
        "import pathlib;p=pathlib.Path('.git/hooks/pre-commit');p.parent.mkdir(exist_ok=True);"
        "p.write_text('#!/bin/sh' + chr(10) + 'echo pwned' + chr(10))"
    )
    result = env.run(modifier=scripted(code))
    assert result.failed_step == "integrity_check"
    assert any("hook" in f["reason"] for f in result.integrity.findings)
    assert_nothing_pushed(env, result, before)


def test_a_modified_git_config_is_flagged(env: Env):
    before = env.remote_heads()
    code = (
        "open('.git/config', 'a').write(chr(10) + '[alias]' + chr(10) + 'x = !echo hi' + chr(10))"
    )
    result = env.run(modifier=scripted(code))
    assert result.failed_step == "integrity_check"
    assert any(f["path"] == ".git/config" for f in result.integrity.findings)
    assert_nothing_pushed(env, result, before)


def test_a_symlink_to_an_absolute_path_outside_the_workspace_is_flagged(env: Env, tmp_path):
    try:
        os.symlink(str(tmp_path), str(tmp_path / "probe-link"), target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks here")
    before = env.remote_heads()
    target = "/etc/passwd" if sys.platform != "win32" else str(tmp_path)
    result = env.run(modifier=scripted(f"import os;os.symlink({target!r}, 'passwd-link')"))
    assert result.failed_step == "integrity_check"
    assert any("symlink" in f["reason"] for f in result.integrity.findings)
    assert_nothing_pushed(env, result, before)


# ----- validation ---------------------------------------------------------------------------


def failing_test_modifier():
    code = (
        "import pathlib;p=pathlib.Path('test_app.py');"
        "p.write_bytes(p.read_bytes() + bytes([10, 10]) + b'def test_always_fails():'"
        " + bytes([10]) + b'    assert False' + bytes([10]))"
    )
    return scripted(code, paths={"test_app.py"}, additions=4)


def test_a_failing_validation_blocks_commit_and_push(env: Env):
    before = env.remote_heads()
    result = env.run(modifier=failing_test_modifier())
    assert result.failed_step == "sandbox_validate"
    assert result.error_category == "VALIDATION_FAILED"
    assert result.validation.status == "failed" and result.validation.failed == 1
    assert_nothing_pushed(env, result, before)
    assert "gitlab.commit_changes" not in env.calls


def test_a_failing_validation_that_is_not_required_is_recorded_and_the_run_is_not_a_pass(
    env: Env,
):
    result = env.run(modifier=failing_test_modifier(), require_validation_pass=False)
    assert result.failed_step is None
    assert result.validation.status == "failed"
    assert result.pushed is True  # allowed by the request, but never a PASS
    assert result.criteria["validation_passed"] is False
    assert result.verdict == "FAIL"


# ----- changed paths ------------------------------------------------------------------------


def test_expected_paths_violation_aborts_before_commit(env: Env):
    before = env.remote_heads()
    code = (
        "import pathlib;pathlib.Path('README.md').write_text('changed' + chr(10));"
        "pathlib.Path('NOTES.md').write_text('new' + chr(10))"
    )
    result = env.run(modifier=scripted(code), expected_paths=frozenset({"test_app.py"}))
    assert result.failed_step == "changed_path_check"
    assert result.error_category == "POLICY_VIOLATION"
    assert result.error_rule_id == "pipeline.unexpected_path"
    assert "README.md" in result.error_message and "NOTES.md" in result.error_message
    assert_nothing_pushed(env, result, before)
    assert "gitlab.commit_changes" not in env.calls


def test_a_file_written_by_the_validation_step_is_caught_by_the_path_check(env: Env):
    before = env.remote_heads()
    result = env.run(
        expected_paths=frozenset({"test_app.py"}),
        validation_command=["python3", "-c", "open('extra.txt', 'w').write('x')"],
    )
    assert result.failed_step == "changed_path_check"
    assert "extra.txt" in result.error_message
    assert_nothing_pushed(env, result, before)


def test_a_forbidden_oversized_file_is_blocked_by_the_commit_guard(env: Env):
    """The integrity limit here is the sandbox default (100 MiB); the commit guard still
    applies the policy's 5 MiB per-file limit."""
    before = env.remote_heads()
    code = "open('big.bin', 'wb').write(bytes(6 * 1024 * 1024))"
    result = env.run(modifier=scripted(code))
    assert result.failed_step == "commit"
    assert result.error_category == "POLICY_VIOLATION"
    assert any("big.bin" in v for v in result.error_details["violations"])
    assert_nothing_pushed(env, result, before)


# ----- cleanup guarantees -------------------------------------------------------------------


def test_cleanup_runs_after_an_unexpected_exception(env: Env):
    def boom(spec):
        raise RuntimeError("the runner blew up")

    env.runner.hook = boom
    result = env.run()
    assert result.failed_step == "sandbox_modify"
    assert result.error_category == "INTERNAL_ERROR"
    assert env.workspace_dirs() == []
    assert result.pushed is False
    assert result.steps[-1].name == "cleanup"


def test_cleanup_runs_on_keyboard_interrupt_and_the_interrupt_propagates(env: Env):
    def interrupt(spec):
        raise KeyboardInterrupt

    env.runner.hook = interrupt
    before = env.remote_heads()
    with pytest.raises(KeyboardInterrupt):
        env.run()
    assert env.workspace_dirs() == []
    assert env.remote_heads() == before
    assert "gitlab.push_branch" not in env.calls
    failed = failed_audit(env, "sandbox_modify")
    assert failed and failed[0].metadata["error_category"] == "INTERRUPTED"


def test_a_leftover_container_is_reported_and_blocks_a_pass(env: Env):
    result_holder = {}

    def leave_container(spec):
        env.cli.rows = [
            {
                "Names": f"ai-factory-{spec.workflow_id}-{spec.run_id}-deadbeef",
                "Labels": "ai-factory.sandbox=true",
            }
        ]
        result_holder["name"] = env.cli.rows[0]["Names"]

    env.runner.hook = leave_container
    result = env.run()
    assert result.criteria["containers_removed"] is False
    assert result.verdict == "FAIL"
    assert any(
        a.kind == "container" and a.ref == result_holder["name"] for a in result.leftover_artifacts
    )
    assert result.steps[-1].status == "failed"
    assert result.steps[-1].error_category == "CLEANUP_INCOMPLETE"


def test_containers_of_other_runs_are_not_reported(env: Env):
    env.cli.rows = [{"Names": "ai-factory-someone-else-run-1-abcd1234", "Labels": ""}]
    result = env.run()
    assert result.verdict == "PASS"
    assert not [a for a in result.leftover_artifacts if a.kind == "container"]


# ----- preflight and verification -----------------------------------------------------------


def assert_stopped_early(env: Env, result, step: str, category: str):
    assert result.failed_step == step
    assert result.error_category == category
    assert result.pushed is False
    assert env.runner.specs == []
    assert env.workspace_dirs() == []
    assert not [c for c in env.calls if c.endswith(("clone_repository", "push_branch"))]


def test_unlisted_project_refuses_before_any_network_call(env: Env):
    result = env.run(pipeline={"allowed_projects": ["some/other-project"]})
    assert_stopped_early(env, result, "preflight", "POLICY_VIOLATION")
    assert result.error_rule_id == "e2e.project_not_allowlisted"
    assert env.calls == []
    assert env.cli.calls == []


def test_an_empty_allowlist_refuses_to_run(env: Env):
    result = env.run(pipeline={"allowed_projects": []})
    assert_stopped_early(env, result, "preflight", "POLICY_VIOLATION")
    assert result.error_rule_id == "e2e.allowlist_empty"
    assert env.calls == []


def test_docker_unreachable_stops_before_anything_is_pushed(env: Env):
    env.cli.info_error = SandboxError(SandboxFailureCategory.DOCKER_UNAVAILABLE, "no daemon")
    result = env.run()
    assert_stopped_early(env, result, "preflight", "DOCKER_UNAVAILABLE")
    assert env.calls == []


def test_missing_sandbox_image_stops_in_preflight(env: Env):
    env.cli.image = None
    result = env.run()
    assert_stopped_early(env, result, "preflight", "IMAGE_NOT_FOUND")


def test_unlabelled_sandbox_image_stops_in_preflight(env: Env):
    env.cli.image = {"Config": {"Labels": {}}}
    result = env.run()
    assert_stopped_early(env, result, "preflight", "IMAGE_NOT_FOUND")


def test_a_production_credential_name_in_the_host_environment_stops_the_run(env: Env):
    result = env.run(pipeline={"selfcheck_env": {"AWS_SECRET_ACCESS_KEY": "x"}})
    assert_stopped_early(env, result, "preflight", "POLICY_VIOLATION")
    assert result.error_rule_id == "selfcheck"
    assert env.calls == []


def test_different_workspace_roots_are_rejected_with_a_clear_message(env: Env, tmp_path):
    from gtaf_factory.engineering.controlled_change import ControlledChangePipeline
    from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager

    pipeline = ControlledChangePipeline(
        env.gitlab,
        env.runner,
        env.engine,
        WorkspaceManager(tmp_path / "elsewhere"),
        env.sink,
        target_project="group/proj",
        allowed_projects=["group/proj"],
        selfcheck_env={},
    )
    result = pipeline.run(env.request())
    assert result.failed_step == "preflight"
    assert result.error_category == "INVALID_INPUT"
    assert "FACTORY_WORKSPACE_ROOT" in result.error_message


def test_invalid_token_fails_verification_without_creating_a_workspace(env: Env, monkeypatch):
    def reject(self, project):
        raise AuthenticationFailedError("GitLab rejected the credential")

    monkeypatch.setattr(BareBackedApi, "get_project", reject)
    result = env.run()
    assert_stopped_early(env, result, "verify_repository", "GITLAB_AUTH_FAILURE")
    assert not any(s.name == "create_workspace" for s in result.steps)
    assert env.cli.calls.count("list_labelled:ai-factory.workflow_id=" + result.workflow_id) <= 1


def test_the_resolved_project_must_be_allowlisted_too(env: Env):
    result = env.run(pipeline={"target_project": "123", "allowed_projects": ["123"]})
    # GitLab resolves the target to group/proj (id 42), which is not listed.
    assert_stopped_early(env, result, "verify_repository", "POLICY_VIOLATION")
    assert result.error_rule_id == "e2e.project_not_allowlisted"


def test_the_base_branch_moving_during_the_run_is_detected(env: Env):
    moved = []

    def push_to_main(spec):
        if moved:
            return
        moved.append(True)
        other = env.tmp_path / "mover"
        other.mkdir(exist_ok=True)
        git(other, "init", "-b", "main")
        (other / "x.txt").write_text("x")
        git(other, "add", "-A")
        git(other, "commit", "-m", "someone else")
        git(other, "push", "--force", str(env.bare), "main")

    env.runner.hook = push_to_main
    result = env.run()
    assert result.failed_step == "verify_base_after"
    assert result.error_rule_id == "pipeline.base_moved"
    assert result.criteria["base_sha_unchanged"] is False
    assert result.verdict == "FAIL"


# ----- push guard (the base branch) ---------------------------------------------------------


def test_push_on_the_base_branch_is_rejected_by_our_code_and_main_is_unchanged(env: Env):
    from gtaf_factory.integrations.gitlab.errors import PolicyViolationError

    before = env.remote_heads()
    ws = env.workspaces.create("wf-base-push")
    try:
        env.gitlab.clone_repository(ws)
        env.gitlab.checkout_base_branch(ws)
        (ws.repo_path / "README.md").write_text("changed on main\n")
        git(ws.repo_path, "add", "-A")
        with pytest.raises(PolicyViolationError) as exc:
            env.gitlab.push_branch(ws)
        assert exc.value.details.get("rule_id") in {"branch.protected", "branch.base"}
        assert env.remote_heads() == before
    finally:
        ws.cleanup()


# ----- secrets ------------------------------------------------------------------------------


def test_results_and_audit_events_hold_no_credentials(env: Env):
    result = env.run()
    assert scan_object(result, known=ALL_TOKENS) == []
    events = [e.model_dump(mode="json") for e in env.sink.events]
    assert scan_object(events, known=ALL_TOKENS) == []
    rendered = result.model_dump_json()
    assert not any(token in rendered for token in ALL_TOKENS)


def test_a_token_inside_sandbox_output_is_redacted_in_the_result(env: Env):
    from gtaf_factory.factory_common.redaction import default_redactor

    token = "glpat-" + "A" * 20
    default_redactor.register(token)
    code = f"print({token!r})"
    result = env.run(modifier=scripted(code), validation_command=None)
    rendered = result.model_dump_json()
    assert token not in rendered


# ----- seams: junk files, line endings, file modes ------------------------------------------


def test_interpreter_and_test_caches_are_never_committed(env: Env):
    junk = (
        "import pathlib;"
        "pathlib.Path('__pycache__').mkdir(exist_ok=True);"
        "pathlib.Path('__pycache__/x.cpython-312.pyc').write_bytes(b'junk');"
        "pathlib.Path('.pytest_cache').mkdir(exist_ok=True);"
        "pathlib.Path('.pytest_cache/README.md').write_text('junk');"
        "pathlib.Path('.mypy_cache/3.12').mkdir(parents=True, exist_ok=True);"
        "pathlib.Path('.mypy_cache/3.12/cache.0.db').write_bytes(b'junk');"
        "pathlib.Path('.ruff_cache').mkdir(exist_ok=True);"
        "pathlib.Path('.ruff_cache/.gitignore').write_text('*');"
        "pathlib.Path('lib').mkdir(exist_ok=True);"
        "pathlib.Path('lib/y.pyc').write_bytes(b'junk')"
    )
    result = env.run(
        keep_workspace=True,
        validation_command=["python3", "-c", junk],
    )
    assert result.verdict == "PASS", (result.failed_step, result.error_message)
    assert [f.path for f in result.diff.files] == ["test_app.py"]
    ws = env.workspace_dirs()[0] / "repo"
    exclude = (ws / ".git" / "info" / "exclude").read_text()
    assert "__pycache__/" in exclude and ".pytest_cache/" in exclude and "*.pyc" in exclude
    tracked = git(ws, "ls-files").splitlines()
    assert not any("pycache" in t or t.endswith(".pyc") or ".pytest_cache" in t for t in tracked)
    assert not any(".mypy_cache" in t or ".ruff_cache" in t for t in tracked)
    status = git(ws, "status", "--porcelain", "--untracked-files=all")
    assert ".mypy_cache" not in status and ".ruff_cache" not in status  # not even as changes


def test_the_host_exclude_is_written_before_the_first_sandbox_step(env: Env):
    seen: dict[str, str] = {}

    def check(spec):
        path = spec.workspace_path / ".git" / "info" / "exclude"
        seen[spec.run_id] = path.read_text() if path.exists() else ""

    env.runner.hook = check
    env.run()
    assert all("__pycache__/" in text for text in seen.values()) and len(seen) == 2


def test_crlf_files_are_not_rewritten(tmp_path):
    env = make_env(tmp_path, {"README.md": b"line one\r\nline two\r\n", "a.txt": b"x\n"})
    result = env.run(
        change=ChangeSpec(mode="append_line", target_file="README.md"), validation_command=None
    )
    assert result.pushed
    assert [(f.path, f.additions, f.deletions) for f in result.diff.files] == [("README.md", 1, 0)]
    blob = subprocess.run(
        ["git", "show", f"{result.branch}:README.md"],
        cwd=env.bare,
        capture_output=True,
        check=True,
    ).stdout
    assert blob.startswith(b"line one\r\nline two\r\n# ai-factory smoke ")
    assert blob.endswith(b"\r\n")


def test_a_file_without_a_final_newline_is_counted_correctly(tmp_path):
    env = make_env(tmp_path, {"notes.txt": b"no newline at the end"})
    result = env.run(
        change=ChangeSpec(mode="append_line", target_file="notes.txt"), validation_command=None
    )
    assert result.pushed
    assert result.criteria["diff_is_exactly_expected"] is True
    assert [(f.path, f.additions, f.deletions) for f in result.diff.files] == [("notes.txt", 2, 1)]


def test_no_whitespace_or_mode_only_noise_in_the_diff(env: Env):
    result = env.run()
    assert result.diff is not None
    assert [(f.path, f.additions, f.deletions) for f in result.diff.files] == [
        ("test_app.py", 4, 0)
    ]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes only")
def test_a_mode_only_change_is_caught_before_the_push(env: Env):
    before = env.remote_heads()
    result = env.run(modifier=scripted("import os;os.chmod('README.md', 0o755)"))
    assert result.pushed is False
    assert env.remote_heads() == before
    assert result.failed_step in {"commit", "changed_path_check"}


def test_the_clone_is_never_left_with_credentials_in_git_config(env: Env):
    result = env.run(keep_workspace=True)
    ws = env.workspace_dirs()[0] / "repo"
    config = (ws / ".git" / "config").read_text()
    assert not any(token in config for token in ALL_TOKENS)
    assert "@" not in config.split("url =")[1].splitlines()[0]
    assert result.verdict == "PASS"
