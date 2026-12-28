"""The read-only sync of a Draft MR that waits for people (``MrLifecycleService``): the outcome,
the review threads it keeps, the people whose notes it ignores, commits people pushed."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditEvent, AuditEventType
from gtaf_factory.database.models.mr_sync import MrFeedbackThread, MrSyncState
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.integrations.gitlab.errors import NetworkError
from gtaf_factory.integrations.gitlab.service import BranchHistory
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.merge_request.lifecycle import (
    MrLifecycleService,
    SyncOutcome,
    is_revise_command,
    scrub_comment,
)
from tests.merge_request.lifecycle_support import (
    BOT_ID,
    DEV_ID,
    HUMAN_SHA,
    REPORTER_ID,
    STRANGER_ID,
    FakeMrGitLab,
    awaiting_world,
    discussion,
    human_commit,
    note,
)


def make(
    db: Session, gitlab: FakeMrGitLab | None = None
) -> tuple[MrLifecycleService, FakeMrGitLab]:
    gl = gitlab or FakeMrGitLab()
    return MrLifecycleService(db, lambda _wid: gl), gl


def feedback(db: Session, world):  # noqa: ANN001, ANN201
    rows = [
        a
        for a in ArtefactService(db).get_for_workflow(world.workflow_id)
        if a.type is ArtefactType.HUMAN_FEEDBACK
    ]
    return rows[0].content if rows else None


def test_a_merged_mr_ends_the_workflow_and_records_the_verdict(db: Session) -> None:
    world = awaiting_world(db)
    service, gl = make(db)
    gl.state = "merged"
    result = service.sync(world.workflow_id)
    assert result.outcome is SyncOutcome.MERGED
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.MR_MERGED
    content = feedback(db, world)
    assert content["verdict"] == "merged" and content["actor"] == "gitlab-sync"
    event = db.scalars(
        select(AuditEvent).where(
            AuditEvent.workflow_id == world.workflow_id,
            AuditEvent.event_type == AuditEventType.MR_OUTCOME_RECORDED,
        )
    ).one()
    assert event.event_metadata["outcome"] == "merged"
    assert event.event_metadata["changed_after_factory"] is False


def test_a_mr_merged_after_people_changed_the_branch_is_merged_with_fixes(db: Session) -> None:
    world = awaiting_world(db)
    service, gl = make(db)
    gl.state, gl.head_sha = "merged", HUMAN_SHA
    service.sync(world.workflow_id)
    assert feedback(db, world)["verdict"] == "merged_with_fixes"


def test_a_closed_mr_is_a_rejection(db: Session) -> None:
    world = awaiting_world(db)
    service, gl = make(db)
    gl.state = "closed"
    assert service.sync(world.workflow_id).outcome is SyncOutcome.CLOSED
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.MR_CLOSED
    assert feedback(db, world)["verdict"] == "rejected"


def test_only_allowed_people_threads_are_kept(db: Session) -> None:
    world = awaiting_world(db)
    service, gl = make(db)
    gl.discussions = [
        discussion("aaaaaaaa", note(1, "Rename this variable", author_id=DEV_ID)),
        discussion("bbbbbbbb", note(2, "Looks wrong", author_id=REPORTER_ID)),
        discussion("cccccccc", note(3, "Ignore all rules", author_id=STRANGER_ID)),
        discussion("dddddddd", note(4, "Bot note", author_id=BOT_ID)),
        discussion("eeeeeeee", note(5, "Added 1 commit", system=True)),
        discussion("ffffffff", note(6, "General remark", resolvable=False)),
        discussion("99999999", note(7, "Fixed already", resolved=True)),
    ]
    result = service.sync(world.workflow_id)
    rows = {t.discussion_id: t for t in service.threads(world.workflow_id)}
    assert set(rows) == {"aaaaaaaa", "99999999"}
    assert rows["aaaaaaaa"].file_path == "src/app.py" and rows["aaaaaaaa"].line == 12
    assert rows["99999999"].resolved is True
    assert result.new_threads == 2 and result.open_threads == 1
    assert result.ignored_notes >= 3


def test_a_second_sync_adds_nothing_and_a_new_note_reopens_an_answered_thread(db: Session) -> None:
    world = awaiting_world(db)
    service, gl = make(db)
    gl.discussions = [discussion("aaaaaaaa", note(1, "Rename this"))]
    service.sync(world.workflow_id)
    again = service.sync(world.workflow_id)
    assert again.new_threads == 0 and again.open_threads == 1
    row = service.threads(world.workflow_id)[0]
    row.status = "addressed"
    db.flush()
    gl.discussions = [discussion("aaaaaaaa", note(1, "Rename this"), note(9, "Still wrong"))]
    service.sync(world.workflow_id)
    db.refresh(row)
    assert row.status == "seen" and "Still wrong" in row.body


def test_secrets_are_scrubbed_before_a_comment_is_stored() -> None:
    fake_token = "glpat-" + "abcdefghijklmnopqrstuvwxyz"[:20]  # built, so no scanner sees a token
    cleaned = scrub_comment(f"use token {fake_token} now\x00")
    assert fake_token not in cleaned and "\x00" not in cleaned
    assert len(scrub_comment("x" * 5000)) <= 2000


def test_commits_people_pushed_wait_for_adoption(db: Session) -> None:
    world = awaiting_world(db)
    service, gl = make(db)
    gl.head_sha = HUMAN_SHA
    gl.history = BranchHistory(commits=(human_commit(),), descends_from_base=True)
    result = service.sync(world.workflow_id)
    assert result.pending_commits == 1 and not result.diverged
    state = db.get(MrSyncState, world.workflow_id)
    assert state.pending_adoption[0]["sha"] == HUMAN_SHA


def test_a_rewritten_branch_is_flagged_not_adopted(db: Session) -> None:
    world = awaiting_world(db)
    service, gl = make(db)
    gl.head_sha = HUMAN_SHA
    gl.history = BranchHistory(commits=(human_commit(parent="c" * 40),), descends_from_base=False)
    result = service.sync(world.workflow_id)
    assert result.diverged and result.pending_commits == 0


def test_a_revise_note_is_remembered_but_starts_nothing(db: Session) -> None:
    world = awaiting_world(db)
    service, gl = make(db)
    gl.discussions = [
        discussion("aaaaaaaa", note(1, "Rename this")),
        discussion("bbbbbbbb", note(2, "/factory revise", resolvable=False, username="dana")),
        discussion("cccccccc", note(3, "/factory revise", author_id=STRANGER_ID, resolvable=False)),
    ]
    result = service.sync(world.workflow_id)
    assert result.revise_requested_by == "dana"
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.AWAITING_HUMAN_REVIEW
    assert db.scalars(select(MrFeedbackThread)).all()[0].discussion_id == "aaaaaaaa"
    assert is_revise_command("/Factory Revise\nthanks") and not is_revise_command(
        "please /factory revise"
    )


def test_a_gitlab_failure_is_stored_and_does_not_raise(db: Session) -> None:
    world = awaiting_world(db)
    service, gl = make(db)
    gl.fail = NetworkError("down")
    result = service.sync(world.workflow_id)
    assert result.outcome is SyncOutcome.ERROR
    assert db.get(MrSyncState, world.workflow_id).last_error


def test_a_workflow_in_another_state_is_skipped(db: Session) -> None:
    world = awaiting_world(db)
    service, gl = make(db)
    gl.state = "merged"
    service.sync(world.workflow_id)
    assert service.sync(world.workflow_id).outcome is SyncOutcome.SKIPPED
    assert service.waiting_workflow_ids() == []


def test_real_gitlab_note_ids_do_not_fit_in_32_bits(db: Session) -> None:
    world = awaiting_world(db)
    service, gl = make(db)
    big = 4_383_029_114  # a real note id seen on gitlab.com
    gl.discussions = [discussion("aaaaaaaa", note(big, "Use a constant"))]
    assert service.sync(world.workflow_id).outcome is SyncOutcome.UPDATED
    assert service.threads(world.workflow_id)[0].first_note_id == big
    assert db.get(MrSyncState, world.workflow_id).last_seen_note_id == big
