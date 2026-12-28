"""Pipeline behaviour with the real GitLabService and real git against a local bare remote."""

from __future__ import annotations

import pytest

from gtaf_factory.engineering.models import ChangeSpec
from tests.engineering.conftest import Env, scripted

EXPECTED_STEPS = [
    "preflight",
    "verify_repository",
    "record_base_before",
    "create_workspace",
    "clone",
    "checkout_base",
    "create_feature_branch",
    "snapshot",
    "sandbox_modify",
    "integrity_check",
    "sandbox_validate",
    "changed_path_check",
    "commit",
    "push",
    "history_and_diff",
    "draft_mr",
    "verify_base_after",
    "cleanup",
]

# Order in which the pipeline may first use each service call.
EXPECTED_GITLAB_ORDER = [
    "verify_repository",
    "get_remote_ref_sha",
    "clone_repository",
    "checkout_base_branch",
    "create_feature_branch",
    "commit_changes",
    "push_branch",
    "get_commit_history",
    "create_draft_merge_request",
]


def first_index(calls: list[str], name: str) -> int:
    return calls.index(f"gitlab.{name}")


def test_happy_path_passes_with_every_exit_criterion(env: Env):
    heads_before = env.remote_heads()
    result = env.run()

    assert result.verdict == "PASS", (result.failed_step, result.error_message, result.criteria)
    assert [s.name for s in result.steps] == EXPECTED_STEPS
    assert all(s.status == "ok" for s in result.steps)
    assert result.branch == f"ai-factory/{result.story_id}-smoke-check"
    assert result.base_sha_before == result.base_sha_after == heads_before["main"]
    heads_after = env.remote_heads()
    assert heads_after["main"] == heads_before["main"]
    assert heads_after[result.branch] == result.commit_sha == result.remote_branch_sha
    assert result.commit_trailers == {
        "Workflow-ID": result.workflow_id,
        "Story-ID": result.story_id,
        "Engineering-Run": result.run_id,
    }
    assert result.commit_author == "ai-factory-bot"
    assert result.diff is not None
    assert [(f.path, f.additions, f.deletions) for f in result.diff.files] == [
        ("test_app.py", 4, 0)
    ]
    mr = result.merge_request
    assert mr is not None and mr.draft and mr.state == "opened" and mr.idempotent
    assert mr.second_call_iid == mr.iid
    assert result.validation is not None and result.validation.status == "passed"
    assert result.validation.new_test_passed is True
    assert all(v is not False for v in result.criteria.values())
    assert env.workspace_dirs() == []


def test_steps_use_the_services_in_the_intended_order(env: Env):
    env.run()
    indexes = [first_index(env.calls, name) for name in EXPECTED_GITLAB_ORDER]
    assert indexes == sorted(indexes)
    assert env.calls.index("gitlab.commit_changes") < env.calls.index("gitlab.push_branch")


def test_only_the_trusted_side_writes_to_git(env: Env):
    env.run()
    assert [s.workspace_path.name for s in env.runner.specs] == ["repo", "repo"]
    for spec in env.runner.specs:
        assert spec.command[0] in {"python3", "pytest"}  # never git, never docker
        assert spec.network_mode.value == "none"
        assert spec.git_read_only is True
        assert spec.env == {"PYTHONDONTWRITEBYTECODE": "1"}
    assert env.runner.contexts == ["validation", "validation"]


def test_every_sandbox_command_goes_through_the_policy_engine(env: Env, monkeypatch):
    seen: list[tuple[list[str], str]] = []
    original = env.engine.check_command

    def spy(argv, *, context, workflow_id=None):
        seen.append((list(argv), context))
        return original(argv, context=context, workflow_id=workflow_id)

    monkeypatch.setattr(env.engine, "check_command", spy)
    env.run()
    commands = [a[0] for a, _ in seen]
    assert commands.count("python3") >= 1 and commands.count("pytest") >= 1
    assert {ctx for _, ctx in seen} == {"validation"}


def test_audit_events_carry_actor_policy_hash_and_ids(env: Env):
    result = env.run()
    events = [e for e in env.sink.events if e.event_type.startswith("pipeline.")]
    types = [e.event_type for e in events]
    assert types.count("pipeline.step_started") == len(EXPECTED_STEPS) - 1  # cleanup has no start
    assert types.count("pipeline.step_completed") == len(EXPECTED_STEPS)
    assert "pipeline.step_failed" not in types
    for event in events:
        assert event.actor_id == "engineering_pipeline"
        assert event.workflow_id == result.workflow_id
        assert event.metadata["policy_hash"] == env.engine.policy_hash
        assert event.metadata["run_id"] == result.run_id


def test_a_second_run_with_another_story_is_independent(env: Env):
    first = env.run()
    second = env.run()
    assert first.verdict == second.verdict == "PASS"
    assert first.branch != second.branch
    assert first.merge_request.iid == second.merge_request.iid  # the fake API numbers MRs alike
    heads = env.remote_heads()
    assert {first.branch, second.branch} <= set(heads)
    assert heads[first.branch] != heads[second.branch] or first.commit_sha != second.commit_sha
    assert first.base_sha_after == second.base_sha_before


def test_no_mr_skips_the_merge_request_step(env: Env):
    result = env.run(create_draft_mr=False)
    assert result.verdict == "PASS"
    assert result.merge_request is None
    assert [s.status for s in result.steps if s.name == "draft_mr"] == ["skipped"]
    assert not any("create_draft_merge_request" in call for call in env.calls)


def test_reuse_resumes_the_branch_without_a_duplicate_mr(env: Env):
    story = "US-955555"
    first = env.run(story_id=story, change=ChangeSpec(mode="append_line"))
    second = env.run(
        story_id=story, change=ChangeSpec(mode="append_line"), if_branch_exists="reuse"
    )
    assert first.verdict == "PASS", first.error_message
    assert second.verdict == "PASS", (second.failed_step, second.error_message)
    assert second.branch == first.branch
    assert second.merge_request.iid == first.merge_request.iid
    assert second.merge_request.first_call_reused is True
    # the second run's diff is cumulative: both smoke lines are on the branch
    assert second.diff.files[0].additions == 2


def test_fail_mode_stops_on_an_existing_branch_before_any_sandbox_starts(env: Env):
    story = "US-955556"
    assert env.run(story_id=story).verdict == "PASS"
    started = len(env.runner.specs)
    second = env.run(story_id=story, if_branch_exists="fail")
    assert second.verdict == "FAIL"
    assert second.failed_step == "create_feature_branch"
    assert second.error_category == "BRANCH_ALREADY_EXISTS"
    assert len(env.runner.specs) == started
    assert second.pushed is False


def test_append_line_mode_touches_only_the_named_file(env: Env):
    result = env.run(change=ChangeSpec(mode="append_line", target_file="README.md"))
    assert result.verdict == "PASS", (result.failed_step, result.error_message)
    assert [(f.path, f.additions) for f in result.diff.files] == [("README.md", 1)]


def test_validation_can_be_skipped_but_then_the_run_is_not_a_pass(env: Env):
    result = env.run(validation_command=None)
    assert result.validation.status == "skipped"
    assert result.pushed is True
    assert result.verdict == "FAIL"
    assert result.criteria["validation_passed"] is False


def test_keep_workspace_leaves_it_and_lists_it(env: Env):
    result = env.run(keep_workspace=True)
    assert result.verdict == "PASS"
    assert len(env.workspace_dirs()) == 1
    assert any(a.kind == "workspace" for a in result.leftover_artifacts)
    assert result.criteria["workspace_removed"] is None


def test_leftover_artifacts_list_the_remote_branch_and_mr(env: Env):
    result = env.run()
    kinds = {a.kind: a.ref for a in result.leftover_artifacts}
    assert kinds["branch"] == result.branch
    assert kinds["merge_request"] == f"!{result.merge_request.iid}"


def test_scripted_stand_in_can_be_replaced_without_touching_the_trusted_steps(env: Env):
    modifier = scripted(
        "import pathlib;pathlib.Path('NOTES.md').write_text('hello' + chr(10))",
        paths={"NOTES.md"},
        additions=1,
    )
    result = env.run(modifier=modifier, expected_paths=frozenset({"NOTES.md"}))
    assert result.verdict == "PASS", (result.failed_step, result.error_message)
    assert [f.path for f in result.diff.files] == ["NOTES.md"]


# The fake runner really applies the limit, so the lowest value leaves a slow machine room to start.
@pytest.mark.parametrize("timeout", [30, 599, 600])
def test_sandbox_timeout_is_passed_through_when_it_only_tightens(env: Env, timeout: int):
    result = env.run(sandbox_timeout_seconds=timeout)
    assert result.verdict == "PASS"
    assert {s.timeout_seconds for s in env.runner.specs} == {timeout}


def test_sandbox_timeout_may_not_loosen_the_policy(env: Env):
    result = env.run(sandbox_timeout_seconds=601)
    assert result.failed_step == "preflight"
    assert result.error_category == "POLICY_VIOLATION"
    assert result.error_rule_id == "pipeline.timeout_loosened"
    assert env.runner.specs == []
    assert env.calls == []
