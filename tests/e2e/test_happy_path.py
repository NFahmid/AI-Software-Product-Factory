"""The exit criterion against the real demo repo: a controlled change on a temporary branch,
pushed and opened as a Draft MR, without touching the protected branch."""

from __future__ import annotations

import pytest

from gtaf_factory.engineering.models import ChangeSpec
from tests.e2e.conftest import RunFn
from tests.e2e.helpers.gitlab_probe import Probe

pytestmark = pytest.mark.e2e

NEW_TEST = "test_missed_sessions_empty_schedule"


def test_full_run_succeeds_against_the_demo_repo(
    run_pipeline: RunFn, components, probe: Probe, settings
):
    base_before = probe.branch_sha("main")
    result = run_pipeline()

    assert result.verdict == "PASS", (result.failed_step, result.error_message, result.criteria)
    assert result.branch == f"ai-factory/{result.story_id}-smoke-check"

    # the branch is on the remote, at the commit the trusted side created
    assert probe.branch_sha(result.branch) == result.commit_sha == result.remote_branch_sha

    # author and trailers, read back from GitLab itself
    commit = probe.commit(result.commit_sha)
    assert commit["author_name"] == settings.gitlab_bot_name
    for trailer in (
        f"Workflow-ID: {result.workflow_id}",
        f"Story-ID: {result.story_id}",
        f"Engineering-Run: {result.run_id}",
    ):
        assert trailer in commit["message"]

    # exactly one file changed, with the expected additions
    paths = [d["new_path"] for d in probe.commit_diff(result.commit_sha)]
    assert paths == ["test_app.py"]
    assert [(f.path, f.additions, f.deletions) for f in result.diff.files] == [
        ("test_app.py", 4, 0)
    ]
    new_text = probe.file_text("test_app.py", result.commit_sha)
    assert f"def {NEW_TEST}():" in new_text

    # the protected branch did not move
    assert (
        result.base_sha_before == result.base_sha_after == base_before == probe.branch_sha("main")
    )

    # Draft MR: draft, open, no auto-merge, created once and idempotent
    mr = probe.mr(result.merge_request.iid)
    assert mr["draft"] is True and mr["state"] == "opened"
    assert mr["source_branch"] == result.branch and mr["target_branch"] == "main"
    assert not mr.get("merge_when_pipeline_succeeds")
    assert not mr.get("auto_merge_enabled", False)
    assert len(probe.open_mrs_for(result.branch)) == 1
    again = components.gitlab.create_draft_merge_request(
        result.workflow_id, result.branch, "smoke-check", "again"
    )
    assert again.iid == result.merge_request.iid and again.reused is True
    assert result.merge_request.idempotent and result.merge_request.second_call_iid == again.iid

    # validation ran in the sandbox, offline, and reported the new test passing
    assert result.validation.status == "passed" and result.validation.new_test_passed is True
    assert result.validation.passed >= 4
    for run in result.sandbox_runs:
        assert run.network_mode == "none" and run.git_read_only is True
        assert run.container_removed is True and run.exit_code == 0
    assert [r.step for r in result.sandbox_runs] == ["modify", "validate"]
    assert result.criteria["workspace_removed"] is True


def test_a_second_run_with_a_different_story_is_independent(run_pipeline: RunFn, probe: Probe):
    first = run_pipeline()
    second = run_pipeline()
    assert first.verdict == "PASS" and second.verdict == "PASS"
    assert first.story_id != second.story_id and first.branch != second.branch
    assert first.merge_request.iid != second.merge_request.iid
    assert probe.branch_sha(first.branch) == first.commit_sha
    assert probe.branch_sha(second.branch) == second.commit_sha
    assert first.base_sha_after == second.base_sha_before == probe.branch_sha("main")


def test_reuse_resumes_the_branch_without_a_duplicate_mr(
    run_pipeline: RunFn, probe: Probe, story_id
):
    change = ChangeSpec(mode="append_line")
    first = run_pipeline(story_id, change=change)
    second = run_pipeline(story_id, change=change, if_branch_exists="reuse")
    assert first.verdict == "PASS" and second.verdict == "PASS", second.error_message
    assert second.branch == first.branch
    assert second.merge_request.iid == first.merge_request.iid
    assert second.merge_request.first_call_reused is True
    assert len(probe.open_mrs_for(first.branch)) == 1
    assert probe.branch_sha(second.branch) == second.commit_sha != first.commit_sha
    assert second.diff.files[0].additions == 2  # both smoke lines are on the branch now


def test_fail_mode_raises_branch_already_exists_before_any_sandbox_starts(
    run_pipeline: RunFn, probe: Probe, story_id
):
    first = run_pipeline(story_id)
    assert first.verdict == "PASS"
    second = run_pipeline(story_id, if_branch_exists="fail")
    assert second.verdict == "FAIL"
    assert second.failed_step == "create_feature_branch"
    assert second.error_category == "BRANCH_ALREADY_EXISTS"
    assert second.sandbox_runs == [] and second.pushed is False
    assert probe.branch_sha(first.branch) == first.commit_sha  # the first run's branch is intact
