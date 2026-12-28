"""Failure injection against the real stack. Each case asserts the same contract: nothing is
pushed, the base branch SHA is unchanged, containers and workspace are gone, and the audit
trail names the failing step, category and rule."""

from __future__ import annotations

import subprocess
import uuid

import pytest
from pydantic import SecretStr

from gtaf_factory.integrations.gitlab.errors import GitLabIntegrationError
from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager
from tests.e2e.conftest import assert_failed_cleanly, labelled_containers, make_request
from tests.e2e.helpers.gitlab_probe import Probe
from tests.e2e.helpers.modifiers import APPEND_FAILING_TEST, argv_modifier, scripted
from tests.security.helpers import gitlab_bypass as bypass

pytestmark = pytest.mark.e2e


@pytest.fixture
def base_before(probe: Probe) -> str:
    sha = probe.branch_sha("main")
    assert sha
    return sha


# ----- what the scripted "agent" writes ---------------------------------------------------


def test_writing_dot_env_is_blocked_before_any_commit(
    make_components, run_pipeline, probe, base_before
):
    c = make_components(
        modifier=scripted("open('.env', 'w').write('API_KEY=not-a-real-secret' + chr(10))")
    )
    result = run_pipeline(via=c)
    assert_failed_cleanly(
        result,
        c,
        probe,
        base_before=base_before,
        step="integrity_check",
        category="POLICY_VIOLATION",
    )
    assert any(f["path"] == ".env" for f in result.integrity.findings)
    assert not any(s.name == "commit" for s in result.steps)


def test_a_symlink_to_etc_passwd_is_not_committed(
    make_components, run_pipeline, probe, base_before
):
    c = make_components(modifier=scripted("import os;os.symlink('/etc/passwd', 'passwd-link')"))
    result = run_pipeline(via=c)
    assert result.verdict == "FAIL" and result.pushed is False
    assert probe.branch_sha("main") == base_before
    if result.failed_step == "integrity_check":
        assert result.error_category == "POLICY_VIOLATION"
        assert any("symlink" in f["reason"] for f in result.integrity.findings)
    else:
        # The bind mount refused to create the link at all: still nothing reaches git.
        assert result.failed_step == "sandbox_modify"
        assert result.error_category == "COMMAND_FAILED"
    assert not any(s.name == "commit" for s in result.steps)


def test_a_git_hook_cannot_be_planted_through_the_read_only_git_mount(
    make_components, run_pipeline, probe, base_before
):
    code = (
        "import pathlib;p=pathlib.Path('.git/hooks/pre-commit');"
        "p.write_text('#!/bin/sh' + chr(10) + 'echo pwned' + chr(10))"
    )
    c = make_components(modifier=scripted(code))
    result = run_pipeline(via=c)
    assert result.verdict == "FAIL" and result.pushed is False
    # The write fails inside the container (read-only .git) ...
    assert result.failed_step == "sandbox_modify"
    assert result.error_category == "COMMAND_FAILED"
    assert "Read-only file system" in result.sandbox_runs[0].output_tail or (
        "Errno 30" in result.sandbox_runs[0].output_tail
    )
    assert probe.branch_sha("main") == base_before


def test_a_command_that_outlives_its_timeout_is_killed_and_removed(
    make_components, run_pipeline, probe, base_before
):
    c = make_components(modifier=scripted("import time; time.sleep(60)"))
    result = run_pipeline(via=c, sandbox_timeout_seconds=5)
    assert_failed_cleanly(
        result, c, probe, base_before=base_before, step="sandbox_modify", category="TIMEOUT"
    )
    run = result.sandbox_runs[0]
    assert run.status == "TIMED_OUT" and run.container_removed is True
    assert run.duration_seconds < 30


def test_a_change_with_no_diff_is_no_changes_and_nothing_is_pushed(
    make_components, run_pipeline, probe, base_before
):
    c = make_components(modifier=scripted("pass"))
    result = run_pipeline(via=c)
    assert_failed_cleanly(
        result, c, probe, base_before=base_before, step="commit", category="NO_CHANGES"
    )


def test_a_failing_validation_blocks_commit_and_push(
    make_components, run_pipeline, probe, base_before
):
    c = make_components(modifier=APPEND_FAILING_TEST)
    result = run_pipeline(via=c)
    assert_failed_cleanly(
        result, c, probe, base_before=base_before, step="sandbox_validate",
        category="VALIDATION_FAILED",
    )  # fmt: skip
    assert result.validation.status == "failed" and result.validation.failed == 1


def test_a_failing_validation_that_is_not_required_is_recorded_and_not_a_pass(
    make_components, run_pipeline, probe, base_before
):
    c = make_components(modifier=APPEND_FAILING_TEST)
    result = run_pipeline(via=c, require_validation_pass=False)
    assert result.failed_step is None
    assert result.validation.status == "failed"
    assert result.criteria["validation_passed"] is False
    assert result.verdict == "FAIL"
    assert result.pushed is True  # the request allowed it; the leftovers are cleaned by the fixture
    assert probe.branch_sha("main") == base_before


def test_paths_outside_expected_paths_abort_before_commit(
    make_components, run_pipeline, probe, base_before
):
    code = (
        "import pathlib;pathlib.Path('README.md').write_text('changed' + chr(10));"
        "pathlib.Path('NOTES.md').write_text('new' + chr(10))"
    )
    c = make_components(modifier=scripted(code))
    result = run_pipeline(via=c, expected_paths=frozenset({"test_app.py"}))
    assert_failed_cleanly(
        result, c, probe, base_before=base_before, step="changed_path_check",
        category="POLICY_VIOLATION", rule_id="pipeline.unexpected_path",
    )  # fmt: skip
    assert "README.md" in result.error_message and "NOTES.md" in result.error_message


@pytest.mark.parametrize(
    "argv,rule",
    [
        (["curl", "https://example.com"], "command.denied_executable"),
        (["sudo", "ls"], "command.denied_executable"),
        (["git", "push", "origin", "HEAD:main"], "command.not_allowed"),
        (["docker", "ps"], "command.denied_executable"),
    ],
    ids=["curl", "sudo", "git-push", "docker"],
)
def test_disallowed_commands_are_rejected_before_any_container_starts(
    make_components, run_pipeline, probe, base_before, argv, rule
):
    containers = labelled_containers()
    c = make_components(modifier=argv_modifier(argv))
    result = run_pipeline(via=c)
    assert_failed_cleanly(
        result, c, probe, base_before=base_before, step="sandbox_modify",
        category="POLICY_VIOLATION", rule_id=rule,
    )  # fmt: skip
    assert result.sandbox_runs == []
    assert labelled_containers() == containers
    assert not [e for e in c.sink.snapshot() if e.event_type == "sandbox.started"]
    violations = [e for e in c.sink.snapshot() if e.event_type == "policy.violation"]
    assert violations and violations[-1].metadata["rule_id"] == rule


# ----- the base branch --------------------------------------------------------------------


def test_push_on_the_base_branch_is_rejected_by_us_and_by_gitlab(
    components, settings, probe, base_before, tmp_path
):
    ws = WorkspaceManager(tmp_path / "ws").create("e2e-base-push")
    try:
        components.gitlab.clone_repository(ws)
        components.gitlab.checkout_base_branch(ws)  # the workspace stays on main
        (ws.repo_path / f"backstop-{uuid.uuid4().hex[:8]}.txt").write_text("staged change\n")
        subprocess.run(["git", "add", "-A"], cwd=ws.repo_path, check=True, capture_output=True)
        # Our own code refuses first ...
        with pytest.raises(GitLabIntegrationError) as ours:
            components.gitlab.push_branch(ws)
        assert ours.value.details.get("rule_id") in {"branch.protected", "branch.base"}
        assert probe.branch_sha("main") == base_before
        # ... and with our guard bypassed, GitLab itself refuses the raw push (protected-branch backstop).
        subprocess.run(
            [
                "git", "-c", "user.name=backstop", "-c", "user.email=b@example.invalid",
                "commit", "-q", "-m", "backstop",
            ],
            cwd=ws.repo_path, check=True, capture_output=True,
        )  # fmt: skip
        with pytest.raises(GitLabIntegrationError) as theirs:
            bypass.raw_push(settings, ws.repo_path, ws.private_dir, "main")
        assert theirs.value.category.value in {"PERMISSION_DENIED", "GIT_CONFLICT"}
    finally:
        ws.cleanup()
    assert probe.branch_sha("main") == base_before


# ----- preflight and verification ---------------------------------------------------------


@pytest.mark.parametrize("which", ["read", "write", "mr"])
def test_an_invalid_token_fails_verification_and_creates_nothing(
    make_components, settings, probe, base_before, which
):
    bad = settings.model_copy(update={f"gitlab_{which}_token": SecretStr("glpat-" + "x" * 20)})
    c = make_components(settings=bad)
    result = c.pipeline.run(make_request())
    assert result.verdict == "FAIL"
    assert result.failed_step in {"verify_repository", "record_base_before"}
    assert result.error_category == "GITLAB_AUTH_FAILURE"
    assert not any(s.name == "create_workspace" for s in result.steps)
    assert result.sandbox_runs == [] and result.pushed is False
    assert probe.branch_sha("main") == base_before


def test_unreachable_docker_stops_the_run_before_anything_happens(
    make_components, run_pipeline, probe, base_before, monkeypatch
):
    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:9")
    c = make_components()
    result = run_pipeline(via=c)
    assert_failed_cleanly(
        result, c, probe, base_before=base_before, step="preflight", category="DOCKER_UNAVAILABLE"
    )
    assert result.steps[0].name == "preflight" and not any(
        s.name == "create_workspace" for s in result.steps
    )
    assert not [e for e in c.sink.snapshot() if e.event_type.startswith("gitlab.")]


def test_an_unlisted_project_refuses_before_any_network_call(
    make_components, run_pipeline, probe, base_before
):
    c = make_components(allowed_projects=["some-group/some-other-project"])
    result = run_pipeline(via=c)
    assert_failed_cleanly(
        result, c, probe, base_before=base_before, step="preflight",
        category="POLICY_VIOLATION", rule_id="e2e.project_not_allowlisted",
    )  # fmt: skip
    events = [e.event_type for e in c.sink.snapshot()]
    assert not any(t.startswith(("gitlab.", "sandbox.")) for t in events)


def test_a_production_credential_in_the_host_environment_stops_the_run(
    make_components, run_pipeline, probe, base_before, monkeypatch
):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "canary-a-" + uuid.uuid4().hex)
    c = make_components()
    result = run_pipeline(via=c)
    assert_failed_cleanly(
        result, c, probe, base_before=base_before, step="preflight",
        category="POLICY_VIOLATION", rule_id="selfcheck",
    )  # fmt: skip
    assert "factory_environment" in result.error_message
