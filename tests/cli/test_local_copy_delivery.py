"""Local copies inside the delivery half: prepared after the push confirmation, one sync per pushed
iteration, released at the end, and never able to change what the workflow does.

Real: the delivery loop (``tests/review_loop``), the local copy service, the database, git against a
local bare remote. Fake: the coding harness, the Reviewer's model and the CI sandbox.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.cli.driver import WorkflowDriver
from gtaf_factory.cli.settings import CliOptions
from gtaf_factory.database.models import LocalCopy, LocalCopyVersion, LocalVersionStatus
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.local_copies.config import factory_dir
from gtaf_factory.orchestrator.local_copies.layout import CopyLayout
from gtaf_factory.orchestrator.local_copies.lock import CopyLock
from gtaf_factory.orchestrator.local_copies.models import CopyIdentity, LocalCopyConfig
from gtaf_factory.orchestrator.local_copies.service import LocalCopyService
from tests.cli.support import DOWN, ENTER
from tests.cli.test_delivery import FakeStack, state_of
from tests.review_loop.support import (
    LoopEnv,
    make_loop_env,
    review_changes_required,
    review_passed,
)

#: When this module was collected: anything the tests wrote would be newer.
_COLLECTED_AT = time.time()

LIVE = CliOptions(allow_push=True)


class GitLabStack(FakeStack):
    """The fake stack plus the real ``GitLabService`` the loop pushes through."""

    def __init__(self, loop: LoopEnv, engine: Any) -> None:
        super().__init__(loop.deps(), loop.run_env.deps.repository, engine)
        self.gitlab = loop.run_env.deps.gitlab


def stack_factory(loop: LoopEnv, policy):  # type: ignore[no-untyped-def]
    def factory(db: Session, progress: Any = None) -> GitLabStack:
        loop.review_service._progress = progress
        return GitLabStack(loop, policy)

    return factory


def make_service(db: Session, loop: LoopEnv, root: Path) -> LocalCopyService:
    @contextmanager
    def session() -> Iterator[Session]:
        try:
            yield db
        finally:
            db.rollback()

    return LocalCopyService(
        session,
        LocalCopyConfig(enabled=True, root=root),
        host="test-host",
        gitlab_for=lambda _connection: loop.run_env.deps.gitlab,
    )


def folder_of(db: Session, root: Path) -> CopyLayout:
    return CopyLayout(root, db.scalars(select(LocalCopy)).one().folder)


# ----- the happy path -------------------------------------------------------------------------


def test_a_correction_loop_leaves_one_version_with_both_iterations(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_changes_required(), review_passed()])
    service = make_service(db, loop, tmp_path / "copies")
    ctx = make_ctx(
        "y",
        ENTER,
        options=LIVE,
        delivery_factory=stack_factory(loop, policy),
        local_copies=lambda: service,
    )

    WorkflowDriver(ctx).drive(loop.workflow_id)

    shown = terminal.output
    assert "Local copy cloned" in shown
    assert "Local copy: iteration 1" in shown and "Local copy: iteration 2" in shown
    assert shown.index("Local copy cloned") < shown.index("Local copy: iteration 1")
    assert state_of(db, loop.workflow_id) is WorkflowState.REVIEW_PASSED  # as without the feature

    version = db.scalars(select(LocalCopyVersion)).one()
    assert version.status is LocalVersionStatus.IN_PROGRESS  # decided when the workflow ends
    assert [i["iteration"] for i in version.iterations] == [1, 2]
    assert version.workflow_id == loop.workflow_id
    layout = folder_of(db, tmp_path / "copies")
    heads = loop.run_env.remote_heads()
    pushed = next(sha for name, sha in heads.items() if name.startswith("ai-factory/"))
    assert version.final_sha == pushed  # the copy holds exactly what was pushed and reviewed
    # the lock is released when the delivery half returns
    CopyLock(layout.lock_file).acquire()


def test_without_the_feature_nothing_is_printed_or_created(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    ctx = make_ctx("y", ENTER, options=LIVE, delivery_factory=stack_factory(loop, policy))
    assert ctx.local_copies is None

    WorkflowDriver(ctx).drive(loop.workflow_id)

    assert "Local copy" not in terminal.output
    assert state_of(db, loop.workflow_id) is WorkflowState.REVIEW_PASSED
    assert db.scalars(select(LocalCopy)).all() == []


# ----- it can never change the workflow -------------------------------------------------------


def test_a_copy_that_cannot_be_made_shows_one_line_and_the_workflow_goes_on(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    blocked = tmp_path / "copies"
    blocked.write_text("a file, not a folder")  # the root cannot be created
    service = make_service(db, loop, blocked)
    ctx = make_ctx(
        "y",
        ENTER,
        options=LIVE,
        delivery_factory=stack_factory(loop, policy),
        local_copies=lambda: service,
    )

    WorkflowDriver(ctx).drive(loop.workflow_id)

    shown = " ".join(terminal.output.split())  # the temp path decides where the line wraps
    assert shown.count("Local copy unavailable") == 1
    assert "The workflow goes on without it." in shown
    assert "Local copy: iteration" not in shown
    assert len(loop.harness.calls) == 1
    assert state_of(db, loop.workflow_id) is WorkflowState.REVIEW_PASSED


class ExplodingService(LocalCopyService):
    """A service whose methods raise: the tracker must contain it even though the real one never
    does."""

    def prepare(self, *args: Any, **kwargs: Any):  # type: ignore[no-untyped-def]
        raise RuntimeError("boom in prepare")


def test_a_service_that_raises_still_cannot_stop_the_workflow(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    service = make_service(db, loop, tmp_path / "copies")
    exploding = ExplodingService(service._session, service._config, host="h")  # noqa: SLF001
    ctx = make_ctx(
        "y",
        ENTER,
        options=LIVE,
        delivery_factory=stack_factory(loop, policy),
        local_copies=lambda: exploding,
    )

    WorkflowDriver(ctx).drive(loop.workflow_id)

    assert terminal.output.count("Local copy unavailable") == 1
    assert state_of(db, loop.workflow_id) is WorkflowState.REVIEW_PASSED


def test_a_factory_that_raises_is_ignored(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])

    def broken() -> LocalCopyService:
        raise RuntimeError("no settings")

    ctx = make_ctx(
        "y",
        ENTER,
        options=LIVE,
        delivery_factory=stack_factory(loop, policy),
        local_copies=broken,
    )
    WorkflowDriver(ctx).drive(loop.workflow_id)
    assert state_of(db, loop.workflow_id) is WorkflowState.REVIEW_PASSED
    assert "Local copy" not in terminal.output


def test_a_disabled_service_does_nothing(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    service = make_service(db, loop, tmp_path / "copies")
    service._config = LocalCopyConfig(enabled=False, root=tmp_path / "copies")  # noqa: SLF001
    ctx = make_ctx(
        "y",
        ENTER,
        options=LIVE,
        delivery_factory=stack_factory(loop, policy),
        local_copies=lambda: service,
    )
    WorkflowDriver(ctx).drive(loop.workflow_id)
    assert not (tmp_path / "copies").exists() and "Local copy" not in terminal.output


# ----- the person's edits (LC-05) -------------------------------------------------------------


def prepare_then_edit(db: Session, loop: LoopEnv, root: Path) -> Path:
    """A copy from an earlier workflow, in which the person then edited a file."""
    service = make_service(db, loop, root)
    gitlab = loop.run_env.deps.gitlab
    verification = gitlab.verify_repository(str(loop.workflow_id))
    identity = CopyIdentity("local", verification.path_with_namespace, verification.base_branch)
    assert service.prepare(uuid.uuid4(), identity, gitlab).status.value == "READY"
    service.close()
    readme = folder_of(db, root).repo / "README.md"
    readme.write_text("my edit\n", encoding="utf-8")
    return readme


def test_keeping_the_edits_skips_the_copy_for_this_run(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    root = tmp_path / "copies"
    readme = prepare_then_edit(db, loop, root)
    service = make_service(db, loop, root)
    # push confirmation, then the first option (keep), then the "what next" prompt
    ctx = make_ctx(
        "y",
        ENTER,
        ENTER,
        options=LIVE,
        delivery_factory=stack_factory(loop, policy),
        local_copies=lambda: service,
    )

    WorkflowDriver(ctx).drive(loop.workflow_id)

    shown = terminal.output
    assert "you edited 1 file(s)" in shown and "README.md" in shown
    assert "your edits were kept" in shown
    assert readme.read_text(encoding="utf-8") == "my edit\n"
    assert db.scalars(select(LocalCopyVersion)).all() == []
    assert state_of(db, loop.workflow_id) is WorkflowState.REVIEW_PASSED


def test_discarding_the_edits_restores_the_file_and_carries_on(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    root = tmp_path / "copies"
    readme = prepare_then_edit(db, loop, root)
    service = make_service(db, loop, root)
    ctx = make_ctx(
        "y",
        ENTER,
        DOWN + ENTER,  # the second option: discard
        options=LIVE,
        delivery_factory=stack_factory(loop, policy),
        local_copies=lambda: service,
    )

    WorkflowDriver(ctx).drive(loop.workflow_id)

    assert readme.read_text(encoding="utf-8") != "my edit\n"
    assert "Local copy: iteration 1" in terminal.output
    assert len(db.scalars(select(LocalCopyVersion)).one().iterations) == 1


def test_a_copy_in_use_by_another_workflow_is_reported_and_skipped(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    root = tmp_path / "copies"
    holder = make_service(db, loop, root)
    gitlab = loop.run_env.deps.gitlab
    verification = gitlab.verify_repository(str(loop.workflow_id))
    other = uuid.uuid4()
    holder.prepare(
        other,
        CopyIdentity("local", verification.path_with_namespace, verification.base_branch),
        gitlab,
    )
    service = make_service(db, loop, root)
    ctx = make_ctx(
        "y",
        ENTER,
        options=LIVE,
        delivery_factory=stack_factory(loop, policy),
        local_copies=lambda: service,
    )

    WorkflowDriver(ctx).drive(loop.workflow_id)

    shown = terminal.output
    assert "Local copy skipped" in shown and str(other)[:8] in shown
    assert state_of(db, loop.workflow_id) is WorkflowState.REVIEW_PASSED
    holder.close()


def test_the_factory_folder_is_untouched(tmp_path: Path) -> None:
    """The tests above use ``tmp_path``; nothing in the real ``local_copies/`` changed during the run.

    The folder may hold the developer's own copies; none of them may be newer than this module."""
    real = factory_dir() / "local_copies"
    if real.exists():
        assert all(entry.stat().st_mtime < _COLLECTED_AT for entry in real.iterdir())
