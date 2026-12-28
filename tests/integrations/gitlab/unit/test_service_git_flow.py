"""Clone / branch / commit / push / history / diff / MR against a local bare remote."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from gtaf_factory.integrations.gitlab.errors import FailureCategory, GitLabIntegrationError
from gtaf_factory.integrations.gitlab.service import (
    build_commit_message,
    find_forbidden_paths,
    normalise_mr_title,
    parse_status_porcelain_z,
    sanitize_commit_summary,
)
from tests.integrations.gitlab.unit.conftest import ALL_TOKENS, ENGINE, git, gitlab_service

BRANCH = "ai-factory/US-001-reading-schedule"


def expect(category, fn, *a, **kw):
    with pytest.raises(GitLabIntegrationError) as exc:
        fn(*a, **kw)
    assert exc.value.category is category, exc.value
    return exc.value


def write(ws, name, content="x\n"):
    path = ws.repo_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def commit(service, ws, summary="Add stuff", run=None):
    return service.commit_changes(ws, ws.workflow_id, "US-001", summary, run)


# ----- clone / checkout -----------------------------------------------------------------


def test_clone(service, workspace, remote, sink):
    result = service.clone_repository(workspace)
    assert result.repo_path == workspace.repo_path and (workspace.repo_path / "README.md").exists()
    assert result.base_commit_sha == git(remote, "rev-parse", "main")
    cfg = (workspace.repo_path / ".git" / "config").read_text()
    assert (
        not any(t in cfg for t in ALL_TOKENS)
        and "@" not in cfg.split("[remote")[1].split("[branch")[0]
    )
    assert git(workspace.repo_path, "config", "user.name") == "ai-factory-bot"
    assert git(workspace.repo_path, "config", "user.email") == "ai-factory-bot@example.invalid"


def test_clone_twice_rejected(service, cloned):
    expect(FailureCategory.INVALID_INPUT, service.clone_repository, cloned)


def test_clone_depth_parameter(service, workspace):
    assert service.clone_repository(workspace, depth=1).depth == 1
    assert git(workspace.repo_path, "rev-parse", "--is-shallow-repository") == "true"


def test_operations_before_clone_rejected(service, workspace):
    expect(FailureCategory.INVALID_INPUT, service.checkout_base_branch, workspace)
    expect(FailureCategory.INVALID_INPUT, service.push_branch, workspace)


def test_checkout_base_branch(service, branched, remote):
    result = service.checkout_base_branch(branched)
    assert result.branch == "main" and result.head_sha == git(remote, "rev-parse", "main")
    assert git(branched.repo_path, "branch", "--show-current") == "main"


def test_checkout_base_detects_divergence(service, cloned):
    git(
        cloned.repo_path,
        "-c",
        "user.name=x",
        "-c",
        "user.email=x@y",
        "commit",
        "--allow-empty",
        "-m",
        "local",
    )
    expect(FailureCategory.GIT_CONFLICT, service.checkout_base_branch, cloned)


# ----- feature branch -------------------------------------------------------------------


def test_create_feature_branch(service, cloned, remote, sink):
    info = service.create_feature_branch(cloned, "US-001", "Reading Schedule")
    assert info.name == BRANCH and not info.reused
    assert git(cloned.repo_path, "branch", "--show-current") == BRANCH
    assert info.base_sha == info.head_sha == git(remote, "rev-parse", "main")
    assert "gitlab.branch_created" in sink.types()


def test_a_recorded_branch_name_is_used_and_still_checked(service, cloned):
    name = f"{BRANCH}-65545ec0"
    info = service.create_feature_branch(cloned, "US-001", "Reading Schedule", branch_name=name)
    assert info.name == name
    assert git(cloned.repo_path, "branch", "--show-current") == name
    expect(
        FailureCategory.INVALID_INPUT,
        service.create_feature_branch,
        cloned,
        "US-001",
        "Reading Schedule",
        branch_name="main",
    )


def test_create_feature_branch_rejects_bad_story(service, cloned):
    expect(FailureCategory.INVALID_INPUT, service.create_feature_branch, cloned, "US-1", "x")


def test_create_feature_branch_rejects_bad_if_exists(service, cloned):
    expect(
        FailureCategory.INVALID_INPUT,
        service.create_feature_branch,
        cloned,
        "US-001",
        "x",
        "overwrite",
    )


def test_duplicate_branch_fail_vs_reuse(service, cloned, remote, sink):
    service.create_feature_branch(cloned, "US-001", "Reading Schedule")
    write(cloned, "a.txt")
    commit(service, cloned)
    service.push_branch(cloned)

    err = expect(
        FailureCategory.BRANCH_ALREADY_EXISTS,
        service.create_feature_branch,
        cloned,
        "US-001",
        "Reading Schedule",
    )
    assert err.details["remote"] is True

    service.checkout_base_branch(cloned)
    info = service.create_feature_branch(cloned, "US-001", "Reading Schedule", if_exists="reuse")
    assert info.reused and info.existed_remotely
    assert info.head_sha == git(remote, "rev-parse", BRANCH)
    assert "gitlab.branch_reused" in sink.types()


def test_reuse_works_in_a_fresh_workspace(service, workspace, tmp_path, remote):
    from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager

    service.clone_repository(workspace)
    service.create_feature_branch(workspace, "US-001", "Reading Schedule")
    write(workspace, "a.txt")
    commit(service, workspace)
    service.push_branch(workspace)

    other = WorkspaceManager(tmp_path / "ws").create("wf-2")
    try:
        service.clone_repository(other)
        info = service.create_feature_branch(other, "US-001", "Reading Schedule", if_exists="reuse")
        assert info.reused
        assert (other.repo_path / "a.txt").exists()
        assert (
            git(other.repo_path, "rev-parse", "--abbrev-ref", "@{upstream}") == f"origin/{BRANCH}"
        )
    finally:
        other.cleanup()


def test_local_only_branch_counts_as_existing(service, cloned):
    service.create_feature_branch(cloned, "US-001", "Reading Schedule")
    service.checkout_base_branch(cloned)
    expect(
        FailureCategory.BRANCH_ALREADY_EXISTS,
        service.create_feature_branch,
        cloned,
        "US-001",
        "Reading Schedule",
    )
    assert service.create_feature_branch(
        cloned, "US-001", "Reading Schedule", if_exists="reuse"
    ).reused


# ----- commit ---------------------------------------------------------------------------


def test_commit_message_and_info(service, branched, sink):
    write(branched, "src/a.py", "print(1)\n")
    write(branched, "b.txt")
    info = commit(service, branched, "Add reading schedule", run="run-7")
    assert info.files_changed == 2 and info.branch == BRANCH
    body = git(branched.repo_path, "log", "-1", "--format=%B")
    assert body.splitlines()[0] == "US-001: Add reading schedule"
    assert body.splitlines()[1] == ""
    assert (
        "Workflow-ID: wf-1" in body
        and "Story-ID: US-001" in body
        and "Engineering-Run: run-7" in body
    )
    assert (
        git(branched.repo_path, "log", "-1", "--format=%an <%ae>")
        == "ai-factory-bot <ai-factory-bot@example.invalid>"
    )
    assert "gitlab.commit_created" in sink.types()


def test_engineering_run_trailer_optional(service, branched):
    write(branched, "a.txt")
    commit(service, branched)
    assert "Engineering-Run" not in git(branched.repo_path, "log", "-1", "--format=%B")


def test_no_changes(service, branched):
    expect(FailureCategory.NO_CHANGES, commit, service, branched)


def test_commit_refused_on_base_branch(service, cloned):
    write(cloned, "a.txt")
    err = expect(FailureCategory.POLICY_VIOLATION, commit, service, cloned)
    assert "protected" in err.message or "base" in err.message


def test_commit_refused_on_non_feature_branch(service, cloned):
    git(cloned.repo_path, "checkout", "-b", "random-branch")
    write(cloned, "a.txt")
    expect(FailureCategory.POLICY_VIOLATION, commit, service, cloned)


def test_commit_refused_on_detached_head(service, cloned):
    git(cloned.repo_path, "checkout", "--detach")
    write(cloned, "a.txt")
    expect(FailureCategory.POLICY_VIOLATION, commit, service, cloned)


@pytest.mark.parametrize(
    "name",
    [
        ".env",
        ".env.local",
        "config/.env.production",
        "server.pem",
        "a/b/private.key",
        "id_rsa",
        "id_rsa.pub",
        "cert.p12",
        "cert.pfx",
        "SERVER.PEM",
        ".ENV",
    ],
)
def test_forbidden_files_refused_and_nothing_staged(service, branched, name):
    write(branched, "ok.txt")
    write(branched, name, "secret\n")
    err = expect(FailureCategory.POLICY_VIOLATION, commit, service, branched)
    assert any(name in v for v in err.details["violations"])
    assert git(branched.repo_path, "diff", "--cached", "--name-only") == ""


def test_oversized_file_refused(service, branched, tmp_path):
    from tests.integrations.gitlab.unit.conftest import make_settings  # noqa: F401

    # The file-size limit is policy: a YAML change alone changes the guard.
    from tests.policy_support import mutated_engine

    def small_files(trees):
        trees["security_policy.yaml"]["sandbox"]["max_file_bytes"] = 100

    service._policy = mutated_engine(tmp_path, small_files)
    write(branched, "big.bin", "x" * 101)
    err = expect(FailureCategory.POLICY_VIOLATION, commit, service, branched)
    assert "exceeds" in err.details["violations"][0]


def test_nested_git_dir_refused(service, branched):
    nested = branched.repo_path / "vendor" / "lib"
    nested.mkdir(parents=True)
    git(nested, "init")
    (nested / "f.txt").write_text("x")
    expect(FailureCategory.POLICY_VIOLATION, commit, service, branched)


def test_commit_workflow_id_mismatch(service, branched):
    expect(
        FailureCategory.INVALID_INPUT, service.commit_changes, branched, "other-wf", "US-001", "x"
    )


@pytest.mark.parametrize("run", ["bad run", "x\nWorkflow-ID: evil", "", "-x"])
def test_engineering_run_validated(service, branched, run):
    write(branched, "a.txt")
    expect(FailureCategory.INVALID_INPUT, commit, service, branched, "s", run)


def test_unit_helpers():
    assert sanitize_commit_summary("a\r\nb\tc\x00d‮ e  f") == "a b c d e f"
    assert len(sanitize_commit_summary("x" * 500)) == 72
    with pytest.raises(GitLabIntegrationError):
        sanitize_commit_summary(" \n\x00​ ")
    subject, trailers = build_commit_message("US-001", "hi", "wf", None)
    assert subject == "US-001: hi" and trailers == "Workflow-ID: wf\nStory-ID: US-001"
    assert parse_status_porcelain_z(" M a.txt\0?? b c.txt\0R  new.txt\0old.txt\0") == [
        "a.txt",
        "b c.txt",
        "new.txt",
        "old.txt",
    ]
    assert normalise_mr_title("fix it") == "Draft: fix it"
    assert normalise_mr_title("Draft: fix it") == "Draft: fix it"
    assert normalise_mr_title("draft:fix it") == "Draft: fix it"
    assert normalise_mr_title("Draft: Draft: x") == "Draft: x"
    assert normalise_mr_title("Drafting docs") == "Draft: Drafting docs"
    for bad in ("", "  ", "Draft:", "x" * 300):
        with pytest.raises(GitLabIntegrationError):
            normalise_mr_title(bad)
    assert find_forbidden_paths(
        ["a.py", "docs/.env.example"],
        Path("."),
        max_file_bytes=10,
        patterns=ENGINE.forbidden_file_patterns(),
    ) == ["docs/.env.example: matches a forbidden file pattern"]
    assert find_forbidden_paths(
        [".GIT/config", "x/.git/hooks/h"],
        Path("."),
        max_file_bytes=10,
        patterns=ENGINE.forbidden_file_patterns(),
    )


# ----- push -----------------------------------------------------------------------------


def test_push_branch(service, branched, remote, sink):
    write(branched, "a.txt")
    info = commit(service, branched)
    result = service.push_branch(branched)
    assert result.branch == BRANCH and result.remote_verified
    assert result.sha == result.remote_sha == info.sha == git(remote, "rev-parse", BRANCH)
    assert git(branched.repo_path, "config", f"branch.{BRANCH}.remote") == "origin"
    assert git(branched.repo_path, "config", f"branch.{BRANCH}.merge") == f"refs/heads/{BRANCH}"
    assert "gitlab.branch_pushed" in sink.types()
    assert git(remote, "rev-parse", "main") != info.sha  # base untouched


def test_push_to_base_branch_refused_before_any_git_push(service, cloned, remote, sink):
    before = git(remote, "rev-parse", "main")
    write(cloned, "a.txt")
    git(cloned.repo_path, "add", "-A")
    git(cloned.repo_path, "commit", "-m", "sneaky")
    err = expect(FailureCategory.POLICY_VIOLATION, service.push_branch, cloned)
    assert git(remote, "rev-parse", "main") == before
    assert "gitlab.policy_violation" in sink.types()
    assert err.details["branch"] == "main"


@pytest.mark.parametrize(
    "branch", ["master", "develop", "production", "release/1.0", "feature-x", "AI-FACTORY/US-001-x"]
)
def test_push_refuses_every_non_feature_branch(service, cloned, branch):
    git(cloned.repo_path, "checkout", "-b", branch)
    expect(FailureCategory.POLICY_VIOLATION, service.push_branch, cloned)


def test_push_non_fast_forward_is_git_conflict(service, branched, remote, tmp_path):
    write(branched, "a.txt")
    commit(service, branched)
    # Someone else pushes a different commit to the same branch first.
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True, env={**os.environ})
    git(other, "checkout", "-b", BRANCH)
    (other / "z.txt").write_text("z")
    git(other, "add", "-A")
    git(other, "commit", "-m", "theirs")
    git(other, "push", "origin", BRANCH)
    expect(FailureCategory.GIT_CONFLICT, service.push_branch, branched)


def test_push_verifies_remote_sha(service, branched, monkeypatch):
    write(branched, "a.txt")
    commit(service, branched)
    real = service._git.run

    def tamper(args, **kw):
        result = real(args, **kw)
        if args[0] == "ls-remote" and "refs/heads/" + BRANCH in args:
            from dataclasses import replace

            return replace(result, stdout=f"{'0' * 40}\trefs/heads/{BRANCH}\n")
        return result

    monkeypatch.setattr(service._git, "run", tamper)
    expect(FailureCategory.GIT_CONFLICT, service.push_branch, branched)


# ----- history / diff -------------------------------------------------------------------


def test_commit_history(service, branched):
    write(branched, "a.txt")
    commit(service, branched, "First", run="r1")
    write(branched, "b.txt")
    commit(service, branched, "Second")
    history = service.get_commit_history(branched)
    assert [c.subject for c in history] == ["US-001: Second", "US-001: First"]
    assert history[1].workflow_id == "wf-1" and history[1].story_id == "US-001"
    assert history[1].engineering_run == "r1" and history[0].engineering_run is None
    assert history[0].short_sha == history[0].sha[:8] and history[0].author_name == "ai-factory-bot"
    assert len(service.get_commit_history(branched, limit=1)) == 1
    expect(FailureCategory.INVALID_INPUT, service.get_commit_history, branched, 0)


def test_history_empty_on_base(service, cloned):
    assert service.get_commit_history(cloned) == []


def test_diff_single_file(service, branched, sink):
    write(branched, "notes.txt", "one\ntwo\n")
    info = commit(service, branched)
    diff = service.get_diff(branched)
    assert diff.head_sha == info.sha and diff.base_sha != diff.head_sha
    assert diff.files_changed == 1 and diff.total_additions == 2 and diff.total_deletions == 0
    f = diff.files[0]
    assert (f.path, f.status.value, f.additions, f.is_binary) == ("notes.txt", "added", 2, False)
    assert "+one" in f.patch and not f.patch_truncated
    assert not diff.truncated and diff.omitted_files == []
    assert "gitlab.diff_retrieved" in sink.types()


def test_diff_binary_files_carry_metadata_only(service, branched):
    write(branched, "a.txt", "a\n")
    (branched.repo_path / "img.bin").write_bytes(b"\x00\x01\x02\xff" * 10)
    commit(service, branched)
    diff = service.get_diff(branched)
    by_path = {f.path: f for f in diff.files}
    assert by_path["img.bin"].is_binary and by_path["img.bin"].patch == ""
    assert by_path["img.bin"].additions == 0 and not by_path["img.bin"].patch_truncated
    assert not diff.truncated
    md = diff.to_markdown()
    assert "| added |" in md and "(binary)" in md and "```diff" in md


def test_diff_rename_and_delete_against_base(service, cloned, remote, tmp_path):
    # Put a file into the remote base so the feature branch can rename/delete it.
    seed = tmp_path / "seed"
    (seed / "old.txt").write_text("".join(f"line {i}\n" for i in range(40)))
    (seed / "del.txt").write_text("bye\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-m", "more")
    git(seed, "push", str(remote), "main")
    from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager

    ws = WorkspaceManager(tmp_path / "ws").create("wf-r")
    try:
        service.clone_repository(ws)
        service.create_feature_branch(ws, "US-001", "Rename")
        (ws.repo_path / "old.txt").rename(ws.repo_path / "new.txt")
        (ws.repo_path / "del.txt").unlink()
        service.commit_changes(ws, "wf-r", "US-001", "rename")
        diff = service.get_diff(ws)
        by_path = {f.path: f for f in diff.files}
        assert (
            by_path["new.txt"].status.value == "renamed"
            and by_path["new.txt"].old_path == "old.txt"
        )
        assert by_path["del.txt"].status.value == "deleted" and by_path["del.txt"].deletions == 1
        assert "rename from old.txt" in by_path["new.txt"].patch
        assert "old.txt -> new.txt" in diff.to_markdown()
    finally:
        ws.cleanup()


def test_diff_truncation_prefers_small_files_and_reports_it(service, branched):
    write(branched, "a_small.txt", "s\n" * 5)
    write(branched, "b_medium.txt", "m\n" * 100)
    write(branched, "c_large.txt", "L" * 40 + "\n" + "l\n" * 2000)
    write(branched, "d_small2.txt", "t\n" * 5)
    commit(service, branched)
    diff = service.get_diff(branched, max_bytes=700)
    by_path = {f.path: f for f in diff.files}
    assert diff.truncated and diff.max_bytes == 700
    assert by_path["a_small.txt"].patch and not by_path["a_small.txt"].patch_truncated
    assert by_path["d_small2.txt"].patch and not by_path["d_small2.txt"].patch_truncated
    assert by_path["c_large.txt"].patch_truncated
    total = sum(len(f.patch.encode()) for f in diff.files)
    assert total <= 700
    # Stats stay complete even when patches are cut.
    assert diff.files_changed == 4 and by_path["c_large.txt"].additions == 2001
    md = diff.to_markdown()
    assert "incomplete" in md.lower() and "truncated" in md.lower()


def test_diff_omits_files_when_budget_exhausted(service, branched):
    for i in range(6):
        write(branched, f"f{i}.txt", "line\n" * 20 + f"{i}\n")
    commit(service, branched)
    diff = service.get_diff(branched, max_bytes=400)
    assert diff.truncated and diff.omitted_files
    for path in diff.omitted_files:
        f = next(x for x in diff.files if x.path == path)
        assert f.patch == "" and f.patch_truncated
    assert "Omitted entirely" in diff.to_markdown()
    assert sum(len(f.patch.encode()) for f in diff.files) <= 400


def test_diff_markdown_survives_backticks_in_patch(service, branched):
    write(branched, "doc.md", "```python\nprint(1)\n```\n")
    commit(service, branched)
    md = service.get_diff(branched).to_markdown()
    assert "````diff" in md


def test_diff_empty_when_nothing_committed(service, cloned):
    diff = service.get_diff(cloned)
    assert diff.files == [] and diff.base_sha == diff.head_sha and not diff.truncated


def test_diff_redacts_secrets_in_patches(service, branched):
    write(branched, "cfg.txt", f"token={ALL_TOKENS[0]}\n")
    commit(service, branched)
    assert ALL_TOKENS[0] not in service.get_diff(branched).model_dump_json()


def test_diff_budget_validated(service, cloned):
    expect(FailureCategory.INVALID_INPUT, service.get_diff, cloned, 0)


# ----- merge request --------------------------------------------------------------------


def test_create_draft_mr(service, fake_gitlab, sink):
    mr = service.create_draft_merge_request("wf-1", BRANCH, "Reading schedule", "body text")
    assert mr.draft and not mr.reused and mr.iid == 7
    assert mr.title == "Draft: Reading schedule" and mr.target_branch == "main"
    assert mr.description_length == len("body text")
    assert "gitlab.mr_created" in sink.types()
    mr_ops = [c for c in fake_gitlab.calls if c.startswith("mr.") and "get_current_user" not in c]
    assert mr_ops == ["mr.find_open_mrs", "mr.create_mr", "mr.get_mr"]
    assert "write.create_mr" not in fake_gitlab.calls  # only the MR credential creates MRs


def test_mr_is_idempotent(service, fake_gitlab, sink):
    first = service.create_draft_merge_request("wf-1", BRANCH, "t", "d")
    second = service.create_draft_merge_request("wf-1", BRANCH, "t", "d")
    assert second.iid == first.iid and second.reused
    assert fake_gitlab.calls.count("mr.create_mr") == 1
    assert sink.types().count("gitlab.mr_reused") == 1


def test_mr_race_conflict_returns_existing(service, fake_gitlab):
    from gtaf_factory.integrations.gitlab.errors import GitConflictError

    api = service._clients.mr
    original_create = api.create_mr

    def racing_create(*a, **kw):
        original_create(*a, **kw)  # the competing creator wins
        raise GitConflictError("409")

    api.create_mr = racing_create
    mr = service.create_draft_merge_request("wf-1", BRANCH, "t", "d")
    assert mr.reused


def test_mr_not_draft_after_creation_is_policy_violation(service, fake_gitlab, sink):
    fake_gitlab.mr_is_draft = False
    err = expect(
        FailureCategory.POLICY_VIOLATION,
        service.create_draft_merge_request,
        "wf-1",
        BRANCH,
        "t",
        "d",
    )
    assert err.details["iid"] == 7


@pytest.mark.parametrize(
    "branch", ["main", "master", "release/1.0", "refs/heads/main", "ai-factory/../main"]
)
def test_mr_source_branch_validated(service, branch):
    expect(
        FailureCategory.POLICY_VIOLATION,
        service.create_draft_merge_request,
        "wf-1",
        branch,
        "t",
        "d",
    )


def test_mr_input_validation(service):
    expect(
        FailureCategory.INVALID_INPUT, service.create_draft_merge_request, "wf-1", BRANCH, "  ", "d"
    )
    expect(
        FailureCategory.INVALID_INPUT,
        service.create_draft_merge_request,
        "wf-1",
        BRANCH,
        "t",
        "d",
        "bad branch",
    )


def test_mr_description_is_redacted_before_sending(service, fake_gitlab, sink):
    service.create_draft_merge_request("wf-1", BRANCH, "t", f"secret {ALL_TOKENS[0]}")
    created = fake_gitlab.created_mrs[0]
    assert created.description_length == len("secret [REDACTED]")
    assert sink.events[-1].metadata["description_redacted"] is True


def test_mr_custom_target(service):
    mr = service.create_draft_merge_request("wf-1", BRANCH, "t", "d", target_branch="develop")
    assert mr.target_branch == "develop"


# ----- audit / failure behaviour ------------------------------------------------------------


def test_failures_emit_category_and_retryable(service, cloned, sink):
    with pytest.raises(GitLabIntegrationError):
        commit(service, cloned)  # on base branch -> policy violation
    kinds = sink.types()
    assert kinds[-2:] == ["gitlab.policy_violation", "gitlab.failure"]
    failure = sink.events[-1]
    assert (
        failure.metadata["category"] == "POLICY_VIOLATION"
        and failure.metadata["retryable"] is False
    )
    assert failure.actor_type == "system" and failure.actor_id == "gitlab_integration"


def test_unexpected_exceptions_are_wrapped(service, cloned, monkeypatch):
    monkeypatch.setattr(
        service, "_rev_parse", lambda *a, **k: (_ for _ in ()).throw(KeyError("boom"))
    )
    err = expect(FailureCategory.GIT_COMMAND_FAILED, service.checkout_base_branch, cloned)
    assert err.__cause__ is None and "KeyError" in err.message


def test_audit_sink_failure_does_not_break_operations(tmp_path, fake_gitlab):
    from gtaf_factory.integrations.gitlab.api_client import GitLabClients
    from gtaf_factory.integrations.gitlab.git_runner import GitRunner
    from tests.integrations.gitlab.unit.conftest import FakeApi, make_settings

    class Broken:
        def emit(self, event):
            raise RuntimeError("db down")

    clients = GitLabClients(
        read=FakeApi("read", fake_gitlab),
        write=FakeApi("write", fake_gitlab),
        mr=FakeApi("mr", fake_gitlab),
    )
    svc = gitlab_service(
        make_settings(tmp_path),
        audit_sink=Broken(),
        clients=clients,
        git_runner=GitRunner(allow_local_transport=True),
    )
    assert svc.verify_repository("wf-1").base_branch == "main"


def test_full_flow_leaves_no_token_in_audit_or_models(service, workspace, sink, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    service.verify_repository("wf-1")
    service.clone_repository(workspace)
    service.create_feature_branch(workspace, "US-001", "Reading schedule")
    write(workspace, "a.txt")
    commit(service, workspace, "Add", run="r")
    service.push_branch(workspace)
    service.get_commit_history(workspace)
    service.get_diff(workspace)
    service.create_draft_merge_request("wf-1", BRANCH, "t", "d")
    blob = caplog.text + "".join(e.model_dump_json() for e in sink.events)
    assert not any(t in blob for t in ALL_TOKENS)
    assert sink.types() == [
        "gitlab.repository_verified",
        "gitlab.branch_created",
        "gitlab.commit_created",
        "gitlab.branch_pushed",
        "gitlab.diff_retrieved",
        "gitlab.mr_created",
    ]
