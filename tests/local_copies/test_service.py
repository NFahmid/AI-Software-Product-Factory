"""The local copy service against a real local remote and the test database (WU-5)."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models import (
    AuditEvent,
    AuditEventType,
    LocalCopy,
    LocalCopyStatus,
    LocalCopyVersion,
    LocalVersionStatus,
)
from gtaf_factory.orchestrator.local_copies.layout import CopyLayout, confined_rmtree, copy_folder_name
from gtaf_factory.orchestrator.local_copies.lock import CopyBusyError, CopyLock
from gtaf_factory.orchestrator.local_copies.models import (
    LocalCopyError,
    LocalEditsError,
    PrepareStatus,
    SyncStatus,
    VersionNotFoundError,
)
from gtaf_factory.orchestrator.local_copies.service import ref_for
from tests.local_copies.conftest import make_workflow
from tests.local_copies.support import BRANCH, Env, git


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def layout_of(env: Env) -> CopyLayout:
    ident = env.identity
    return CopyLayout(
        env.root, copy_folder_name(ident.gitlab_url, ident.project_path, ident.base_branch)
    )


def audit_types(db: Session, workflow_id) -> list[str]:
    rows = db.scalars(
        select(AuditEvent)
        .where(AuditEvent.workflow_id == workflow_id)
        .order_by(AuditEvent.sequence)
    )
    return [r.event_type.value for r in rows]


def two_iterations(env: Env, db: Session, service, workflow):
    """Prepare, then sync two pushed iterations; returns (base sha, sha1, sha2)."""
    base = env.remote_sha("main")
    assert (
        service.prepare(workflow.workflow_id, env.identity, env.gitlab).status
        is PrepareStatus.READY
    )
    sha1 = env.push_commit(BRANCH, "one.txt", "one\n")
    first = service.sync_iteration(workflow.workflow_id, env.run(1, sha1, base), env.gitlab)
    assert first.status is SyncStatus.SYNCED, first.reason
    sha2 = env.push_commit(BRANCH, "two.txt", "two\n")
    second = service.sync_iteration(workflow.workflow_id, env.run(2, sha2, base), env.gitlab)
    assert second.status is SyncStatus.SYNCED, second.reason
    return base, sha1, sha2


# ----- prepare --------------------------------------------------------------------------------


def test_first_prepare_clones_detached_and_holds_the_lock(env: Env, db: Session) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    outcome = service.prepare(wf.workflow_id, env.identity, env.gitlab)
    layout = layout_of(env)
    assert outcome.status is PrepareStatus.READY and outcome.created
    assert outcome.head_sha == env.remote_sha("main") and outcome.path == layout.path
    assert (layout.repo / "README.md").exists() and (layout.repo / ".git").is_dir()
    assert git(layout.repo, "branch", "--show-current") == ""  # detached
    row = db.scalars(select(LocalCopy)).one()
    assert row.status is LocalCopyStatus.ACTIVE and row.folder == layout.folder
    assert row.base_commit_sha == outcome.head_sha
    with pytest.raises(CopyBusyError) as busy:
        CopyLock(layout.lock_file).acquire()
    assert busy.value.holder["workflow_id"] == str(wf.workflow_id)
    service.close()
    CopyLock(layout.lock_file).acquire()


def test_second_prepare_fetches_the_moved_base_branch(env: Env, db: Session) -> None:
    service = env.service(db)
    first, second = make_workflow(db), make_workflow(db)
    service.prepare(first.workflow_id, env.identity, env.gitlab)
    service.close()
    moved = env.push_commit("main", "moved.txt")
    outcome = service.prepare(second.workflow_id, env.identity, env.gitlab)
    assert outcome.status is PrepareStatus.READY and not outcome.created
    assert outcome.head_sha == moved
    assert (layout_of(env).repo / "moved.txt").exists()
    assert len(db.scalars(select(LocalCopy)).all()) == 1  # one copy per repository and branch
    service.close()


def test_a_second_workflow_is_told_who_holds_the_copy(env: Env, db: Session) -> None:
    service = env.service(db)
    first, second = make_workflow(db), make_workflow(db)
    service.prepare(first.workflow_id, env.identity, env.gitlab)
    other = env.service(db)
    outcome = other.prepare(second.workflow_id, env.identity, env.gitlab)
    assert outcome.status is PrepareStatus.BUSY
    assert str(first.workflow_id)[:8] in (outcome.reason or "")
    assert outcome.holder["workflow_id"] == str(first.workflow_id)
    # the refused service holds nothing and syncs nothing
    sync = other.sync_iteration(second.workflow_id, env.run(1, "a" * 40, "b" * 40), env.gitlab)
    assert sync.status is SyncStatus.SKIPPED
    service.close()


def test_disabled_creates_nothing(env: Env, db: Session) -> None:
    service = env.service(db, enabled=False)
    outcome = service.prepare(make_workflow(db).workflow_id, env.identity, env.gitlab)
    assert outcome.status is PrepareStatus.DISABLED
    assert not env.root.exists()
    assert db.scalars(select(LocalCopy)).all() == []


def test_a_github_failure_is_an_outcome_not_an_exception_and_releases_the_lock(
    env: Env, db: Session
) -> None:
    import shutil

    shutil.rmtree(env.bare, ignore_errors=True)  # the remote is gone: the clone fails
    service = env.service(db)
    outcome = service.prepare(make_workflow(db).workflow_id, env.identity, env.gitlab)
    assert outcome.status is PrepareStatus.FAILED and outcome.reason
    CopyLock(layout_of(env).lock_file).acquire()  # not left locked


def test_the_soft_disk_limit_only_warns(env: Env, db: Session) -> None:
    service = env.service(db, soft_limit_bytes=1)
    outcome = service.prepare(make_workflow(db).workflow_id, env.identity, env.gitlab)
    assert outcome.status is PrepareStatus.READY
    assert outcome.warnings and "LOCAL_COPY_SOFT_LIMIT_GB" in outcome.warnings[0]
    service.close()


# ----- edits in the copy (LC-05) --------------------------------------------------------------


def test_edited_files_are_never_touched_without_a_decision(env: Env, db: Session) -> None:
    service = env.service(db)
    service.prepare(make_workflow(db).workflow_id, env.identity, env.gitlab)
    service.close()
    readme = layout_of(env).repo / "README.md"
    readme.write_text("my edit\n")
    env.push_commit("main", "moved.txt")
    wf = make_workflow(db)
    outcome = service.prepare(wf.workflow_id, env.identity, env.gitlab)
    assert outcome.status is PrepareStatus.NEEDS_DECISION
    assert outcome.edited_files == ["README.md"]
    assert readme.read_text() == "my edit\n" and not (layout_of(env).repo / "moved.txt").exists()
    # keep my edits: nothing is synced this run
    service.keep_edits(wf.workflow_id)
    sha = env.push_commit(BRANCH, "one.txt")
    sync = service.sync_iteration(
        wf.workflow_id, env.run(1, sha, env.remote_sha("main")), env.gitlab
    )
    assert sync.status is SyncStatus.SKIPPED
    assert db.scalars(select(LocalCopyVersion)).all() == []
    assert readme.read_text() == "my edit\n"
    service.close()


def test_discarding_edits_restores_files_removes_untracked_ones_and_goes_on(
    env: Env, db: Session
) -> None:
    service = env.service(db)
    service.prepare(make_workflow(db).workflow_id, env.identity, env.gitlab)
    service.close()
    repo = layout_of(env).repo
    (repo / "README.md").write_text("my edit\n")
    (repo / "notes.txt").write_text("mine\n")
    (repo / "scratch").mkdir()
    (repo / "scratch" / "a.txt").write_text("a\n")
    moved = env.push_commit("main", "moved.txt")
    wf = make_workflow(db)
    assert (
        service.prepare(wf.workflow_id, env.identity, env.gitlab).status
        is PrepareStatus.NEEDS_DECISION
    )
    outcome = service.discard_edits_and_refresh(wf.workflow_id, env.gitlab)
    assert outcome.status is PrepareStatus.READY and outcome.head_sha == moved
    assert (repo / "README.md").read_text() == "hello\n"
    assert not (repo / "notes.txt").exists() and not (repo / "scratch").exists()
    assert (repo / "moved.txt").exists()
    service.close()


def test_untracked_files_alone_do_not_block_a_prepare(env: Env, db: Session) -> None:
    service = env.service(db)
    service.prepare(make_workflow(db).workflow_id, env.identity, env.gitlab)
    service.close()
    (layout_of(env).repo / "notes.txt").write_text("mine\n")
    outcome = service.prepare(make_workflow(db).workflow_id, env.identity, env.gitlab)
    assert outcome.status is PrepareStatus.READY
    assert (layout_of(env).repo / "notes.txt").read_text() == "mine\n"
    service.close()


# ----- following iterations (LC-10, LC-11) ----------------------------------------------------


def test_two_iterations_leave_refs_a_version_and_audit_events(env: Env, db: Session) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    base, sha1, sha2 = two_iterations(env, db, service, wf)
    layout = layout_of(env)
    wfid = str(wf.workflow_id)
    refs = git(layout.repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/factory/")
    assert set(refs.splitlines()) == {
        f"refs/factory/{wfid}/base {base}",
        f"refs/factory/{wfid}/iter-1 {sha1}",
        f"refs/factory/{wfid}/iter-2 {sha2}",
    }
    assert git(layout.repo, "rev-parse", "HEAD") == sha2  # the working tree follows the iteration
    assert (layout.repo / "two.txt").exists()
    assert git(layout.repo, "branch", "--list", "ai-factory/*") == ""  # no local branches
    version = db.scalars(select(LocalCopyVersion)).one()
    assert version.status is LocalVersionStatus.IN_PROGRESS
    assert version.baseline_sha == base and version.final_sha == sha2
    assert version.branch == BRANCH and version.story_id == "US-001"
    assert [(i["iteration"], i["commit_sha"]) for i in version.iterations] == [(1, sha1), (2, sha2)]
    assert audit_types(db, wf.workflow_id).count("LOCAL_COPY_SYNCED") == 2
    record = (layout.version_dir(wfid) / "version.json").read_text(encoding="utf-8")
    assert sha2 in record and wfid in record
    service.close()


def test_a_resynced_iteration_replaces_its_entry(env: Env, db: Session) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    base, _, sha2 = two_iterations(env, db, service, wf)
    service.sync_iteration(wf.workflow_id, env.run(2, sha2, base), env.gitlab)
    version = db.scalars(select(LocalCopyVersion)).one()
    assert [i["iteration"] for i in version.iterations] == [1, 2]
    service.close()


def test_a_branch_that_is_not_the_runs_commit_records_nothing(env: Env, db: Session) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    base = env.remote_sha("main")
    service.prepare(wf.workflow_id, env.identity, env.gitlab)
    env.push_commit(BRANCH, "one.txt")
    outcome = service.sync_iteration(wf.workflow_id, env.run(1, "e" * 40, base), env.gitlab)
    assert outcome.status is SyncStatus.FAILED and "not the engineering run's commit" in (
        outcome.reason or ""
    )
    assert db.scalars(select(LocalCopyVersion)).all() == []
    assert git(layout_of(env).repo, "for-each-ref", "refs/factory/") == ""
    service.close()


@pytest.mark.parametrize(
    "overrides",
    [{"pushed": False}, {"commit_sha": None}, {"branch": None}, {"iteration": None}],
)
def test_a_run_without_a_pushed_commit_is_skipped(env: Env, db: Session, overrides) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    service.prepare(wf.workflow_id, env.identity, env.gitlab)
    run = env.run(1, env.remote_sha("main"), env.remote_sha("main"))
    run.update(overrides)
    assert service.sync_iteration(wf.workflow_id, run, env.gitlab).status is SyncStatus.SKIPPED
    assert db.scalars(select(LocalCopyVersion)).all() == []  # LC-13: no engineering, no version
    service.close()


def test_a_baseline_the_copy_does_not_hold_is_recorded_without_it(env: Env, db: Session) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    service.prepare(wf.workflow_id, env.identity, env.gitlab)
    sha = env.push_commit(BRANCH, "one.txt")
    outcome = service.sync_iteration(wf.workflow_id, env.run(1, sha, "f" * 40), env.gitlab)
    assert outcome.status is SyncStatus.SYNCED and "baseline" in (outcome.reason or "")
    assert db.scalars(select(LocalCopyVersion)).one().baseline_sha is None
    service.close()


def test_an_edit_made_between_iterations_keeps_the_checked_out_commit(
    env: Env, db: Session
) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    base = env.remote_sha("main")
    service.prepare(wf.workflow_id, env.identity, env.gitlab)
    sha1 = env.push_commit(BRANCH, "one.txt")
    service.sync_iteration(wf.workflow_id, env.run(1, sha1, base), env.gitlab)
    (layout_of(env).repo / "one.txt").write_text("edited by a person\n")
    sha2 = env.push_commit(BRANCH, "two.txt")
    outcome = service.sync_iteration(wf.workflow_id, env.run(2, sha2, base), env.gitlab)
    assert outcome.status is SyncStatus.SYNCED and not outcome.checked_out
    assert (layout_of(env).repo / "one.txt").read_text() == "edited by a person\n"
    assert git(layout_of(env).repo, "rev-parse", f"refs/factory/{wf.workflow_id}/iter-2") == sha2
    service.close()


# ----- deciding a version (LC-50, LC-53) ------------------------------------------------------


def test_saving_sets_the_final_ref_and_writes_the_patch(env: Env, db: Session) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    base, _, sha2 = two_iterations(env, db, service, wf)
    service.close()
    assert service.pending_decision(wf.workflow_id) is not None
    info = service.decide_version(
        wf.workflow_id, save=True, actor="alice@example.com", final_state="DRAFT_MR_CREATED"
    )
    layout = layout_of(env)
    wfid = str(wf.workflow_id)
    assert (
        info.status == "SAVED" and info.final_sha == sha2 and info.decided_by == "alice@example.com"
    )
    assert git(layout.repo, "rev-parse", f"refs/factory/{wfid}/final") == sha2
    patch = (layout.version_dir(wfid) / "changes.patch").read_text(encoding="utf-8")
    assert "+++ b/one.txt" in patch and "+++ b/two.txt" in patch
    assert audit_types(db, wf.workflow_id)[-1] == "LOCAL_VERSION_SAVED"
    event = db.scalars(
        select(AuditEvent).where(AuditEvent.event_type == AuditEventType.LOCAL_VERSION_SAVED)
    ).one()
    assert event.actor_id == "alice@example.com" and event.actor_type.value == "HUMAN"
    assert service.pending_decision(wf.workflow_id) is None  # a second finish asks nothing
    with pytest.raises(LocalCopyError):
        service.decide_version(wf.workflow_id, save=False, actor="alice@example.com")


def test_discarding_removes_local_refs_and_files_but_never_the_remote_branch(
    env: Env, db: Session
) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    _, _, sha2 = two_iterations(env, db, service, wf)
    service.close()
    info = service.decide_version(wf.workflow_id, save=False, actor="alice@example.com")
    layout = layout_of(env)
    assert info.status == "DISCARDED"
    assert git(layout.repo, "for-each-ref", "refs/factory/") == ""
    assert not layout.version_dir(str(wf.workflow_id)).exists()
    assert env.remote_has(BRANCH) and env.remote_sha(BRANCH) == sha2  # LC-53
    assert audit_types(db, wf.workflow_id)[-1] == "LOCAL_VERSION_DISCARDED"


def test_a_workflow_without_a_version_has_nothing_to_decide(env: Env, db: Session) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    assert service.pending_decision(wf.workflow_id) is None
    with pytest.raises(VersionNotFoundError):
        service.decide_version(wf.workflow_id, save=True, actor="a@b.c")


def test_a_resumed_workflow_reattaches_to_its_version(env: Env, db: Session) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    base, _, _ = two_iterations(env, db, service, wf)
    service.close()
    service.decide_version(wf.workflow_id, save=True, actor="a@b.c")
    service.prepare(wf.workflow_id, env.identity, env.gitlab)
    sha3 = env.push_commit(BRANCH, "three.txt")
    outcome = service.sync_iteration(wf.workflow_id, env.run(3, sha3, base), env.gitlab)
    assert outcome.status is SyncStatus.SYNCED
    version = db.scalars(select(LocalCopyVersion)).one()
    assert version.status is LocalVersionStatus.IN_PROGRESS and version.decided_at is None
    assert [i["iteration"] for i in version.iterations] == [1, 2, 3]
    service.close()


# ----- menu actions ---------------------------------------------------------------------------


def test_listing_shows_copies_versions_and_size(env: Env, db: Session) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    two_iterations(env, db, service, wf)
    service.close()
    service.decide_version(wf.workflow_id, save=True, actor="a@b.c")
    (copy,) = service.list_copies(with_sizes=True)
    assert copy.project_path == env.identity.project_path and copy.saved_versions == 1
    assert copy.size_bytes and copy.size_bytes > 0 and copy.busy_by is None
    (version,) = service.list_versions(copy.copy_id)
    assert version.workflow_id == wf.workflow_id and version.status == "SAVED"


def test_other_machines_copies_are_not_listed_or_touched(env: Env, db: Session) -> None:
    mine = env.service(db)
    mine.prepare(make_workflow(db).workflow_id, env.identity, env.gitlab)
    mine.close()
    other = env.service(db, host="another-host")
    assert other.list_copies() == []
    (copy,) = mine.list_copies()
    with pytest.raises(LocalCopyError):
        other.delete_copy(copy.copy_id, actor="a@b.c")


def test_checking_out_a_saved_version_switches_the_working_tree(env: Env, db: Session) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    base, _, sha2 = two_iterations(env, db, service, wf)
    service.close()
    info = service.decide_version(wf.workflow_id, save=True, actor="a@b.c")
    other = make_workflow(db)
    service.prepare(other.workflow_id, env.identity, env.gitlab)  # back to the base head
    service.close()
    repo = layout_of(env).repo
    assert not (repo / "two.txt").exists()
    assert service.checkout_version(info.version_id) == sha2
    assert (repo / "two.txt").exists() and git(repo, "rev-parse", "HEAD") == sha2


def test_checkout_and_update_are_refused_with_edits_and_while_in_use(env: Env, db: Session) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    two_iterations(env, db, service, wf)
    (copy,) = service.list_copies()
    info = service.pending_decision(wf.workflow_id)
    assert info is not None
    with pytest.raises(CopyBusyError):  # this very process holds it
        service.refresh_copy(copy.copy_id)
    with pytest.raises(CopyBusyError):
        service.checkout_version(info.version_id)
    assert copy.busy_by is not None
    service.close()
    repo = layout_of(env).repo
    (repo / "README.md").write_text("edit\n")
    with pytest.raises(LocalEditsError) as edits:
        service.refresh_copy(copy.copy_id)
    assert edits.value.files == ["README.md"]
    with pytest.raises(LocalEditsError):
        service.checkout_version(info.version_id)
    assert (repo / "README.md").read_text() == "edit\n"
    assert service.discard_local_edits(copy.copy_id) == []
    assert (repo / "README.md").read_text() == "hello\n"


def test_update_moves_to_the_base_head(env: Env, db: Session) -> None:
    service = env.service(db)
    service.prepare(make_workflow(db).workflow_id, env.identity, env.gitlab)
    service.close()
    moved = env.push_commit("main", "moved.txt")
    (copy,) = service.list_copies()
    assert service.refresh_copy(copy.copy_id) == moved
    assert service.get_copy(copy.copy_id).base_commit_sha == moved


def test_deleting_a_version_removes_its_refs_and_keeps_the_others(env: Env, db: Session) -> None:
    service = env.service(db)
    first, second = make_workflow(db), make_workflow(db)
    two_iterations(env, db, service, first)
    service.close()
    service.decide_version(first.workflow_id, save=True, actor="a@b.c")
    service.prepare(second.workflow_id, env.identity, env.gitlab)
    sha = env.push_commit("ai-factory/US-002-other", "other.txt")
    service.sync_iteration(
        second.workflow_id,
        env.run(
            1, sha, env.remote_sha("main"), branch="ai-factory/US-002-other", story_id="US-002"
        ),
        env.gitlab,
    )
    service.close()
    service.decide_version(second.workflow_id, save=True, actor="a@b.c")
    (copy,) = service.list_copies()
    version = next(
        v for v in service.list_versions(copy.copy_id) if v.workflow_id == first.workflow_id
    )
    service.delete_version(version.version_id, actor="a@b.c")
    refs = git(layout_of(env).repo, "for-each-ref", "--format=%(refname)", "refs/factory/")
    assert str(first.workflow_id) not in refs and str(second.workflow_id) in refs
    assert [v.workflow_id for v in service.list_versions(copy.copy_id)] == [second.workflow_id]
    assert audit_types(db, first.workflow_id)[-1] == "LOCAL_VERSION_DELETED"


def test_deleting_a_copy_removes_the_folder_and_every_version_with_an_audit_event(
    env: Env, db: Session
) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    two_iterations(env, db, service, wf)
    service.close()
    service.decide_version(wf.workflow_id, save=True, actor="a@b.c")
    (copy,) = service.list_copies()
    assert service.delete_copy(copy.copy_id, actor="bob@example.com") == 1
    assert not layout_of(env).path.exists() and env.root.exists()
    assert db.scalars(select(LocalCopy)).one().status is LocalCopyStatus.DELETED
    assert db.scalars(select(LocalCopyVersion)).one().status is LocalVersionStatus.DELETED
    event = db.scalars(
        select(AuditEvent).where(AuditEvent.event_type == AuditEventType.LOCAL_VERSION_DELETED)
    ).one()
    assert event.actor_id == "bob@example.com" and event.workflow_id == wf.workflow_id
    assert service.list_copies() == []
    assert env.remote_has(BRANCH)  # the remote is untouched


def test_deleting_a_copy_is_refused_while_a_workflow_holds_it(env: Env, db: Session) -> None:
    service = env.service(db)
    service.prepare(make_workflow(db).workflow_id, env.identity, env.gitlab)
    (copy,) = service.list_copies()
    with pytest.raises(CopyBusyError):
        service.delete_copy(copy.copy_id, actor="a@b.c")
    assert layout_of(env).repo.exists()
    service.close()
    service.delete_copy(copy.copy_id, actor="a@b.c")


def test_a_deleted_copy_is_recreated_by_the_next_workflow(env: Env, db: Session) -> None:
    service = env.service(db)
    service.prepare(make_workflow(db).workflow_id, env.identity, env.gitlab)
    service.close()
    (copy,) = service.list_copies()
    service.delete_copy(copy.copy_id, actor="a@b.c")
    outcome = service.prepare(make_workflow(db).workflow_id, env.identity, env.gitlab)
    assert outcome.status is PrepareStatus.READY and outcome.created
    row = db.scalars(select(LocalCopy)).one()
    assert row.status is LocalCopyStatus.ACTIVE and row.deleted_at is None
    service.close()


# ----- reconcile and clean up (LC-60, LC-63) --------------------------------------------------


def test_a_folder_removed_by_hand_is_missing_and_its_versions_are_lost(
    env: Env, db: Session
) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    two_iterations(env, db, service, wf)
    service.close()
    confined_rmtree(layout_of(env).path, env.root)  # git's object files are read-only on Windows
    (copy,) = service.list_copies()
    assert copy.missing
    assert db.scalars(select(LocalCopyVersion)).one().status is LocalVersionStatus.LOST
    report = service.cleanup()
    assert report.removed_missing == 1
    assert service.list_copies() == []


def test_a_version_whose_refs_are_gone_is_lost_not_dropped(env: Env, db: Session) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    two_iterations(env, db, service, wf)
    service.close()
    service.decide_version(wf.workflow_id, save=True, actor="a@b.c")
    git(layout_of(env).repo, "update-ref", "-d", ref_for(wf.workflow_id, "final"))
    (copy,) = service.list_copies()
    assert db.scalars(select(LocalCopyVersion)).one().status is LocalVersionStatus.LOST
    assert [v.status for v in service.list_versions(copy.copy_id)] == ["LOST"]


def test_cleanup_removes_leftovers_of_discarded_versions(env: Env, db: Session) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    two_iterations(env, db, service, wf)
    service.close()
    service.decide_version(wf.workflow_id, save=False, actor="a@b.c")
    leftover = layout_of(env).version_dir(str(wf.workflow_id))
    leftover.mkdir(parents=True)
    (leftover / "stray.txt").write_text("x")
    report = service.cleanup()
    assert report.removed_leftovers == 1 and not leftover.exists()
    assert report.total_size_bytes > 0
