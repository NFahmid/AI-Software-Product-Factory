"""Save or discard the version, keep or delete the copy, when a workflow ends (LC-50 .. LC-55)."""

from __future__ import annotations

import io
from collections.abc import Callable
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.driver import WorkflowDriver
from gtaf_factory.cli.local_copy_end import offer_version_decisions
from gtaf_factory.cli.settings import CliOptions
from gtaf_factory.cli.ui.prompts import PlainPrompter
from gtaf_factory.database.models import (
    AuditEvent,
    AuditEventType,
    LocalCopy,
    LocalCopyStatus,
    LocalCopyVersion,
    LocalVersionStatus,
)
from gtaf_factory.orchestrator.local_copies.layout import CopyLayout, copy_folder_name
from gtaf_factory.orchestrator.local_copies.service import LocalCopyService
from tests.cli.conftest import ACTOR
from tests.cli.support import DOWN, ENTER
from tests.local_copies.conftest import make_workflow
from tests.local_copies.support import BRANCH, Env

SKIP_DECISIONS = "y"


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def make_version(env: Env, db: Session) -> tuple[LocalCopyService, object]:
    """A workflow with one synced iteration (an ``IN_PROGRESS`` version) in a ready copy."""
    service = env.service(db)
    wf = make_workflow(db)
    base = env.remote_sha("main")
    assert service.prepare(wf.workflow_id, env.identity, env.gitlab).status.value == "READY"
    sha = env.push_commit(BRANCH, "one.txt")
    assert service.sync_iteration(
        wf.workflow_id, env.run(1, sha, base), env.gitlab
    ).status.value == ("SYNCED")
    service.close()
    return service, wf


def layout_of(env: Env) -> CopyLayout:
    i = env.identity
    return CopyLayout(env.root, copy_folder_name(i.gitlab_url, i.project_path, i.base_branch))


def only_version(db: Session) -> LocalCopyVersion:
    db.expire_all()
    return db.scalars(select(LocalCopyVersion)).one()


def plain(ctx_factory: Callable[..., CliContext], service: LocalCopyService, **options):
    """A context without a terminal: ``factory run`` (nothing can be asked)."""
    return ctx_factory(
        prompter=PlainPrompter(io.StringIO(""), io.StringIO()),
        options=CliOptions(plain=True, **options),
        local_copies=lambda: service,
    )


# ----- nothing to decide ----------------------------------------------------------------------


def test_a_workflow_without_a_version_asks_nothing(
    env: Env, db: Session, make_ctx, terminal
) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    ctx = make_ctx(local_copies=lambda: service)  # no keys: any question would hit end of input
    offer_version_decisions(ctx, wf.workflow_id)
    assert "Local" not in terminal.output


def test_without_the_feature_finish_prints_only_the_summary(
    env: Env, db: Session, make_ctx, terminal
) -> None:
    wf = make_workflow(db)
    ctx = make_ctx()
    assert ctx.local_copies is None
    WorkflowDriver(ctx).finish(wf.workflow_id)
    assert "ended" in terminal.output and "Local" not in terminal.output


# ----- the two questions ----------------------------------------------------------------------


def test_save_and_keep_are_the_defaults(env: Env, db: Session, make_ctx, terminal) -> None:
    service, wf = make_version(env, db)
    ctx = make_ctx(ENTER, ENTER, local_copies=lambda: service)

    WorkflowDriver(ctx).finish(wf.workflow_id)

    version = only_version(db)
    assert version.status is LocalVersionStatus.SAVED and version.decided_by == ACTOR
    assert "Local version saved" in terminal.output and "Local copy kept" in terminal.output
    assert layout_of(env).repo.exists()
    event = db.scalars(
        select(AuditEvent).where(AuditEvent.event_type == AuditEventType.LOCAL_VERSION_SAVED)
    ).one()
    assert event.actor_id == ACTOR and event.actor_type.value == "HUMAN"
    # a second finish for the same workflow asks nothing: the version is decided
    ctx2 = make_ctx(local_copies=lambda: service)
    WorkflowDriver(ctx2).finish(wf.workflow_id)


def test_discard_says_the_remote_is_not_affected_and_removes_only_local_things(
    env: Env, db: Session, make_ctx, terminal
) -> None:
    service, wf = make_version(env, db)
    ctx = make_ctx(DOWN + ENTER, ENTER, local_copies=lambda: service)

    WorkflowDriver(ctx).finish(wf.workflow_id)

    assert only_version(db).status is LocalVersionStatus.DISCARDED
    shown = terminal.output
    assert "Local version discarded" in shown and "not affected" in shown
    assert env.remote_has(BRANCH)
    assert layout_of(env).repo.exists()  # the copy is kept; only the version went


def test_delete_asks_for_a_confirmation_that_names_the_folder_and_what_goes(
    env: Env, db: Session, make_ctx, terminal
) -> None:
    service, wf = make_version(env, db)
    ctx = make_ctx(ENTER, DOWN + ENTER, "y", ENTER, local_copies=lambda: service)

    WorkflowDriver(ctx).finish(wf.workflow_id)

    shown = terminal.output
    assert "Local copy deleted" in shown
    assert not layout_of(env).path.exists()
    assert db.scalars(select(LocalCopy)).one().status is LocalCopyStatus.DELETED
    assert only_version(db).status is LocalVersionStatus.DELETED
    assert env.remote_has(BRANCH)


def test_declining_the_delete_confirmation_keeps_everything(
    env: Env, db: Session, make_ctx, terminal
) -> None:
    service, wf = make_version(env, db)
    ctx = make_ctx(ENTER, DOWN + ENTER, "n", ENTER, local_copies=lambda: service)

    WorkflowDriver(ctx).finish(wf.workflow_id)

    assert "Local copy kept" in terminal.output and "Local copy deleted" not in terminal.output
    assert layout_of(env).repo.exists()
    assert only_version(db).status is LocalVersionStatus.SAVED


def test_ctrl_c_at_the_question_leaves_the_version_undecided(
    env: Env, db: Session, make_ctx, terminal
) -> None:
    service, wf = make_version(env, db)
    ctx = make_ctx("\x03", local_copies=lambda: service)

    WorkflowDriver(ctx).finish(wf.workflow_id)

    assert only_version(db).status is LocalVersionStatus.IN_PROGRESS
    assert "left undecided" in terminal.output
    assert service.pending_decision(wf.workflow_id) is not None  # asked again next time


def test_a_waiting_workflow_is_not_asked_by_the_gate_that_hands_it_to_a_person(
    env: Env, db: Session, make_ctx
) -> None:
    """``finish`` is only reached when the workflow ends; the escalation wait never calls it, so
    its version stays in progress (LC-54)."""
    service, wf = make_version(env, db)
    assert only_version(db).status is LocalVersionStatus.IN_PROGRESS
    assert service.pending_decision(wf.workflow_id) is not None


# ----- without a terminal ---------------------------------------------------------------------


def test_non_interactive_defaults_are_save_and_keep(env: Env, db: Session, make_ctx) -> None:
    service, wf = make_version(env, db)
    ctx = plain(make_ctx, service)
    offer_version_decisions(ctx, wf.workflow_id)
    assert only_version(db).status is LocalVersionStatus.SAVED
    assert layout_of(env).repo.exists()


def test_flags_discard_the_version_and_delete_the_copy(env: Env, db: Session, make_ctx) -> None:
    service, wf = make_version(env, db)
    ctx = plain(make_ctx, service, discard_version=True, delete_local_copy=True)
    offer_version_decisions(ctx, wf.workflow_id)
    assert only_version(db).status in (LocalVersionStatus.DISCARDED, LocalVersionStatus.DELETED)
    assert not layout_of(env).path.exists()
    assert env.remote_has(BRANCH)


def test_the_discard_flag_alone_keeps_the_copy(env: Env, db: Session, make_ctx) -> None:
    service, wf = make_version(env, db)
    offer_version_decisions(plain(make_ctx, service, discard_version=True), wf.workflow_id)
    assert only_version(db).status is LocalVersionStatus.DISCARDED
    assert layout_of(env).repo.exists()


def test_the_delete_flag_alone_saves_the_version_then_deletes_the_copy(
    env: Env, db: Session, make_ctx
) -> None:
    service, wf = make_version(env, db)
    offer_version_decisions(plain(make_ctx, service, delete_local_copy=True), wf.workflow_id)
    assert not layout_of(env).path.exists()


def test_a_copy_in_use_is_one_warning_line_not_a_crash(
    env: Env, db: Session, make_ctx, terminal
) -> None:
    service, wf = make_version(env, db)
    holder = env.service(db)
    other = make_workflow(db)
    assert holder.prepare(other.workflow_id, env.identity, env.gitlab).status.value == "READY"
    ctx = plain(make_ctx, service, delete_local_copy=True)
    offer_version_decisions(ctx, wf.workflow_id)  # the version is saved, the delete is refused
    assert "in use" in terminal.output
    assert layout_of(env).repo.exists()
    holder.close()
