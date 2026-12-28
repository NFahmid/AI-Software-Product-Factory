"""Where the viewer gets file lists and patches: the local copy, else stored data (P2-WU-2)."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models import LocalCopyVersion
from gtaf_factory.orchestrator.local_copies.diffs import (
    DiffFile,
    DiffUnavailable,
    FilesResult,
    LocalCopyDiffs,
    PatchResult,
)
from gtaf_factory.orchestrator.local_copies.layout import CopyLayout, confined_rmtree, copy_folder_name
from gtaf_factory.orchestrator.local_copies.models import LocalCopyConfig
from gtaf_factory.orchestrator.local_copies.service import LocalCopyService
from tests.local_copies.conftest import make_workflow
from tests.local_copies.support import BRANCH, HOST, Env


class FakeStored:
    """What the CLI offers offline: a file list and a patch per path, for iteration 1 only."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def files(self, workflow_id, iteration):  # type: ignore[no-untyped-def]
        self.calls.append("files")
        if iteration != 1:
            return None
        return FilesResult([DiffFile("stored.txt", "added", 1, 0)], "stored", "base")

    def patch(self, workflow_id, iteration, path):  # type: ignore[no-untyped-def]
        self.calls.append("patch")
        if iteration != 1 or path != "stored.txt":
            return None
        return PatchResult("@@ -0,0 +1,1 @@\n+stored\n", False, "stored")


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def provider(env: Env, db: Session, stored=None, gitlab_for=None) -> LocalCopyDiffs:  # type: ignore[no-untyped-def]
    @contextmanager
    def session():  # type: ignore[no-untyped-def]
        try:
            yield db
        finally:
            db.rollback()

    return LocalCopyDiffs(
        session,
        LocalCopyConfig(enabled=True, root=env.root),
        host=HOST,
        gitlab_for=gitlab_for or (lambda _c: env.gitlab),
        stored=stored,
    )


def make_version(env: Env, db: Session, branch: str = BRANCH, story: str = "US-001"):  # type: ignore[no-untyped-def]
    """Two iterations synced for a fresh workflow; returns (service, workflow, shas, base)."""
    service: LocalCopyService = env.service(db)
    wf = make_workflow(db)
    base = env.remote_sha("main")
    assert service.prepare(wf.workflow_id, env.identity, env.gitlab).status.value == "READY"
    sha1 = env.push_commit(branch, "one.txt", "one\n")
    first = env.run(1, sha1, base, branch=branch, story_id=story)
    assert service.sync_iteration(wf.workflow_id, first, env.gitlab).status.value == "SYNCED"
    sha2 = env.push_commit(branch, "two.txt", "two\n")
    second = env.run(2, sha2, base, branch=branch, story_id=story)
    assert service.sync_iteration(wf.workflow_id, second, env.gitlab).status.value == "SYNCED"
    service.close()
    return service, wf, (sha1, sha2), base


def layout_of(env: Env) -> CopyLayout:
    i = env.identity
    return CopyLayout(env.root, copy_folder_name(i.gitlab_url, i.project_path, i.base_branch))


def names(result: FilesResult) -> list[str]:
    return sorted(f.path for f in result.files)


# ----- iterations from the copy ---------------------------------------------------------------


def test_an_iteration_against_the_base_lists_everything_changed_since(
    env: Env, db: Session
) -> None:
    _, wf, (sha1, sha2), base = make_version(env, db)
    diffs = provider(env, db)
    one = diffs.files(wf.workflow_id, 1, "base")
    assert one.source == "local" and names(one) == ["one.txt"] and one.note is None
    assert (one.older_sha, one.newer_sha) == (base, sha1)
    two = diffs.files(wf.workflow_id, 2, "base")
    assert names(two) == ["one.txt", "two.txt"] and two.newer_sha == sha2
    entry = next(f for f in two.files if f.path == "two.txt")
    assert (entry.status, entry.additions, entry.deletions) == ("added", 1, 0)


def test_an_iteration_against_the_previous_one_lists_only_its_own_changes(
    env: Env, db: Session
) -> None:
    _, wf, (sha1, sha2), _ = make_version(env, db)
    diffs = provider(env, db)
    second = diffs.files(wf.workflow_id, 2, "previous")
    assert names(second) == ["two.txt"] and (second.older_sha, second.newer_sha) == (sha1, sha2)
    first = diffs.files(wf.workflow_id, 1, "previous")  # nothing before it: the base
    assert names(first) == ["one.txt"]


def test_a_file_patch_is_the_diff_of_that_file_only(env: Env, db: Session) -> None:
    _, wf, _, _ = make_version(env, db)
    diffs = provider(env, db)
    result = diffs.patch(wf.workflow_id, 2, "base", "two.txt")
    assert result.source == "local" and not result.truncated
    assert "+two" in result.patch and "one.txt" not in result.patch


def test_a_path_that_is_not_a_changed_file_is_refused(env: Env, db: Session) -> None:
    _, wf, _, _ = make_version(env, db)
    diffs = provider(env, db)
    for path in ("README.md", "../README.md", "two.txt ", ":(glob)*", "-x", ""):
        with pytest.raises(DiffUnavailable):
            diffs.patch(wf.workflow_id, 1, "base", path)


def test_an_unknown_against_value_is_refused(env: Env, db: Session) -> None:
    _, wf, _, _ = make_version(env, db)
    with pytest.raises(DiffUnavailable):
        provider(env, db).files(wf.workflow_id, 1, "nonsense")


def test_a_modified_and_a_deleted_file_are_reported(env: Env, db: Session) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    base = env.remote_sha("main")
    service.prepare(wf.workflow_id, env.identity, env.gitlab)
    work = env.tmp_path / "work-edit"
    from tests.local_copies.support import git

    git(env.tmp_path, "clone", "-q", str(env.bare), str(work))
    git(work, "checkout", "-q", "-B", BRANCH, "origin/main")
    (work / "README.md").write_text("hello\nmore\n")
    (work / "app.py").unlink()
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "edit")
    git(work, "push", "-q", "origin", f"{BRANCH}:{BRANCH}")
    sha = git(work, "rev-parse", "HEAD")
    service.sync_iteration(wf.workflow_id, env.run(1, sha, base), env.gitlab)
    service.close()
    result = provider(env, db).files(wf.workflow_id, 1, "base")
    by_path = {f.path: f for f in result.files}
    assert by_path["README.md"].status == "modified" and by_path["README.md"].additions == 1
    assert by_path["app.py"].status == "deleted" and by_path["app.py"].deletions == 1


# ----- falling back ---------------------------------------------------------------------------


def test_without_a_local_copy_the_stored_diff_answers_against_the_base(
    env: Env, db: Session
) -> None:
    wf = make_workflow(db)
    stored = FakeStored()
    diffs = provider(env, db, stored)
    result = diffs.files(wf.workflow_id, 1, "base")
    assert result.source == "stored" and names(result) == ["stored.txt"]
    assert "no local copy" in (result.note or "")
    patch = diffs.patch(wf.workflow_id, 1, "base", "stored.txt")
    assert patch.source == "stored" and "+stored" in patch.patch


def test_without_a_local_copy_or_stored_data_there_is_nothing_to_show(
    env: Env, db: Session
) -> None:
    wf = make_workflow(db)
    with pytest.raises(DiffUnavailable):
        provider(env, db).files(wf.workflow_id, 1, "base")
    with pytest.raises(DiffUnavailable):
        provider(env, db, FakeStored()).files(wf.workflow_id, 2, "base")  # stored has no run 2
    with pytest.raises(DiffUnavailable) as exc:
        provider(env, db, FakeStored()).files(wf.workflow_id, 1, "previous")
    assert "previous iteration needs the local copy" in str(exc.value)


def test_a_version_whose_folder_is_gone_falls_back_with_a_note(env: Env, db: Session) -> None:
    service, wf, _, _ = make_version(env, db)
    confined_rmtree(layout_of(env).path, env.root)
    service.list_copies()  # reconcile marks it missing and the version lost
    result = provider(env, db, FakeStored()).files(wf.workflow_id, 1, "base")
    assert result.source == "stored" and "Showing the stored diff" in (result.note or "")


def test_commits_removed_from_the_copy_fall_back_too(env: Env, db: Session) -> None:
    _, wf, (sha1, _), _ = make_version(env, db)
    # a copy whose objects are gone but whose folder is there: point the iteration at nothing
    version = db.scalars(select(LocalCopyVersion)).one()
    version.iterations = [
        {**version.iterations[0], "commit_sha": "e" * 40},
        *version.iterations[1:],
    ]
    db.flush()
    result = provider(env, db, FakeStored()).files(wf.workflow_id, 1, "base")
    assert result.source == "stored" and "no longer in the local copy" in (result.note or "")


def test_git_being_unavailable_is_a_fallback_not_a_crash(env: Env, db: Session) -> None:
    _, wf, _, _ = make_version(env, db)

    def broken(_connection: uuid.UUID | None):  # type: ignore[no-untyped-def]
        raise RuntimeError("no credentials")

    result = provider(env, db, FakeStored(), gitlab_for=broken).files(wf.workflow_id, 1, "base")
    assert result.source == "stored" and "git is not available" in (result.note or "")


# ----- two versions ---------------------------------------------------------------------------


def test_two_versions_of_one_copy_are_compared_at_their_last_commits(env: Env, db: Session) -> None:
    service, first, (sha1, sha2), _ = make_version(env, db)
    service.decide_version(first.workflow_id, save=True, actor="a@b.c")
    other = make_workflow(db)
    service.prepare(other.workflow_id, env.identity, env.gitlab)
    base = env.remote_sha("main")
    branch = "ai-factory/US-002-other"
    sha = env.push_commit(branch, "other.txt", "other\n")
    service.sync_iteration(
        other.workflow_id, env.run(1, sha, base, branch=branch, story_id="US-002"), env.gitlab
    )
    service.close()
    a, b = version_of(db, first.workflow_id), version_of(db, other.workflow_id)
    diffs = provider(env, db)
    result = diffs.compare_files(a.version_id, b.version_id)
    assert result.source == "local"
    assert names(result) == ["one.txt", "other.txt", "two.txt"]
    assert (result.older_sha, result.newer_sha) == (sha2, sha)
    removed = next(f for f in result.files if f.path == "two.txt")
    assert removed.status == "deleted"
    patch = diffs.compare_patch(a.version_id, b.version_id, "other.txt")
    assert "+other" in patch.patch
    with pytest.raises(DiffUnavailable):
        diffs.compare_patch(a.version_id, b.version_id, "nope.txt")


def version_of(db: Session, workflow_id: uuid.UUID):  # type: ignore[no-untyped-def]
    return db.scalars(
        select(LocalCopyVersion).where(LocalCopyVersion.workflow_id == workflow_id)
    ).one()


def test_comparing_unknown_or_unusable_versions_is_refused(env: Env, db: Session) -> None:
    service, wf, _, _ = make_version(env, db)
    keep = version_of(db, wf.workflow_id)
    other_wf = make_workflow(db)
    service.prepare(other_wf.workflow_id, env.identity, env.gitlab)
    sha = env.push_commit("ai-factory/US-003-x", "x.txt")
    service.sync_iteration(
        other_wf.workflow_id,
        env.run(1, sha, env.remote_sha("main"), branch="ai-factory/US-003-x", story_id="US-003"),
        env.gitlab,
    )
    service.close()
    service.decide_version(other_wf.workflow_id, save=False, actor="a@b.c")
    dropped = version_of(db, other_wf.workflow_id)
    with pytest.raises(DiffUnavailable) as exc:
        provider(env, db).compare_files(keep.version_id, dropped.version_id)
    assert "discarded" in str(exc.value)
    with pytest.raises(DiffUnavailable):
        provider(env, db).compare_files(uuid.uuid4(), uuid.uuid4())
