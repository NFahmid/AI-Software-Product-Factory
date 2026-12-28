"""What happens to a Draft MR after the factory opens it (``AWAITING_HUMAN_REVIEW`` and beyond).

``MrLifecycleService.sync`` is the read-only half: it asks GitLab what became of the MR and
records it. It never changes code, never resolves a thread, never approves or merges.

* **Outcome.** An MR that was merged or closed takes the workflow to ``MR_MERGED`` / ``MR_CLOSED``
  and writes the ``HUMAN_FEEDBACK`` verdict itself (merged as delivered, merged after people
  changed it, or rejected), so the quality metrics need no hand-entered data.
* **Review threads.** Unresolved review discussions from people with at least Developer access
  are stored (scrubbed, capped) as ``MrFeedbackThread`` rows. Notes of the factory's own accounts
  and of people with less access are ignored: the text ends up in a model prompt, so who may write
  it matters. General (non-resolvable) comments are not feedback; a ``/factory revise`` note is
  only a request to start a round.
* **Revise requests.** A ``/factory revise`` note from an allowed person is remembered in
  ``MrSyncState.pending_revise``; nothing starts until a person confirms (CLI or API), because
  reviewers post comments one at a time and a half-finished review must not start work.
* **Commits by people.** Commits pushed on top of the factory's last commit are listed as
  *pending adoption*; a rewritten history is flagged ``diverged``. Neither is touched here.

The workflow row is locked (``FOR UPDATE SKIP LOCKED``), so a laptop CLI and the server sharing one
database never sync the same workflow at once. A GitLab failure is stored on the row and returned;
it never raises out of ``sync_all``.
"""

from __future__ import annotations

import enum
import re
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEvent, AuditEventType
from gtaf_factory.database.models.mr_sync import (
    THREAD_ADDRESSED,
    THREAD_NEEDS_HUMAN,
    THREAD_SEEN,
    MrFeedbackThread,
    MrSyncState,
)
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.factory_common.redaction import default_redactor, get_logger
from gtaf_factory.integrations.gitlab.api_client import MrApiInfo, MrDiscussion, PipelineApiInfo
from gtaf_factory.integrations.gitlab.errors import GitLabIntegrationError
from gtaf_factory.integrations.gitlab.service import BranchHistory
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.feedback.service import FeedbackError, record_feedback
from gtaf_factory.orchestrator.state_machine.audit import make_audit_listener
from gtaf_factory.orchestrator.state_machine.exceptions import InvalidWorkflowTransitionError
from gtaf_factory.orchestrator.state_machine.machine import WorkflowStateMachine
from gtaf_factory.schemas.mr_review_feedback import MAX_BODY_CHARS

logger = get_logger(__name__)

ACTOR_ID = "system:mr-sync"
#: GitLab access level 30 (Developer): the lowest whose notes may steer the factory.
MIN_ACCESS_LEVEL = 30
REVISE_COMMAND = "/factory revise"
MAX_SYNC_BATCH = 50


class MrGitLab(Protocol):
    """The part of ``GitLabService`` the lifecycle uses (tests inject a fake of this)."""

    def get_mr_status(self, workflow_id: str, mr_iid: int) -> MrApiInfo: ...
    def list_mr_review_discussions(self, workflow_id: str, mr_iid: int) -> list[MrDiscussion]: ...
    def list_branch_commits_since(
        self, workflow_id: str, branch: str, base_sha: str
    ) -> BranchHistory: ...
    def member_access_level(self, workflow_id: str, user_id: int) -> int: ...
    def credential_user_ids(self, workflow_id: str) -> frozenset[int]: ...
    def latest_pipeline_for_branch(
        self, workflow_id: str, branch: str
    ) -> PipelineApiInfo | None: ...
    def reply_to_mr_discussion(
        self, workflow_id: str, mr_iid: int, discussion_id: str, body: str
    ) -> int: ...


class SyncOutcome(enum.StrEnum):
    UPDATED = "updated"  # still open; what was read is stored
    MERGED = "merged"
    CLOSED = "closed"
    SKIPPED = "skipped"  # not in AWAITING_HUMAN_REVIEW, no MR record, or another sync holds it
    ERROR = "error"  # GitLab (or the network) failed; the reason is stored


@dataclass
class SyncResult:
    workflow_id: uuid.UUID
    outcome: SyncOutcome
    mr_iid: int | None = None
    mr_url: str | None = None
    mr_state: str | None = None
    pipeline_status: str | None = None
    new_threads: int = 0
    open_threads: int = 0
    pending_commits: int = 0
    diverged: bool = False
    revise_requested_by: str | None = None
    detail: str | None = None
    ignored_notes: int = 0
    changed: bool = field(default=False)

    @property
    def needs_attention(self) -> bool:
        return bool(
            self.open_threads
            or self.pending_commits
            or self.diverged
            or self.revise_requested_by
            or self.outcome in (SyncOutcome.MERGED, SyncOutcome.CLOSED)
        )


# ----- pure helpers -------------------------------------------------------------------------

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def scrub_comment(text: str) -> str:
    """A review comment as stored: secrets removed, control characters dropped, length capped."""
    cleaned = _CONTROL.sub("", default_redactor.redact(text or "")).strip()
    if len(cleaned) > MAX_BODY_CHARS:
        cleaned = cleaned[: MAX_BODY_CHARS - 1].rstrip() + "…"
    return cleaned


def is_revise_command(body: str) -> bool:
    """True when the note's first line is the revise command (case-insensitive)."""
    first = (body or "").strip().splitlines()[:1]
    return bool(first) and first[0].strip().lower() == REVISE_COMMAND


def _thread_resolved(discussion: MrDiscussion) -> bool:
    resolvable = [n for n in discussion.notes if n.resolvable]
    return bool(resolvable) and all(n.resolved for n in resolvable)


def _is_resolvable(discussion: MrDiscussion) -> bool:
    return any(n.resolvable for n in discussion.notes)


def _not_our_mr(mr: MrApiInfo, recorded_url: str | None, recorded_branch: str) -> str | None:
    """Why ``mr`` is not the merge request this workflow opened (None: it is).

    Merge request numbers repeat between repositories, so the number alone proves nothing: the
    settings used to read may point at another project (``.env`` changed, a wrong connection).
    """
    url_differs = recorded_url is not None and mr.web_url.rstrip("/") != recorded_url.rstrip("/")
    if url_differs or mr.source_branch != recorded_branch:
        return (
            f"GitLab's merge request !{mr.iid} is not the one this workflow opened "
            f"(expected {recorded_url or recorded_branch}). Check that the workflow's repository "
            "(or .env) points at the project it was created on; nothing was changed."
        )
    return None


# ----- the service --------------------------------------------------------------------------


class MrLifecycleService:
    def __init__(
        self,
        db: Session,
        gitlab_for: Callable[[uuid.UUID], MrGitLab],
        *,
        audit: AuditService | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._db = db
        self._gitlab_for = gitlab_for
        self._audit = audit or AuditService(db)
        self._artefacts = ArtefactService(db)
        self._now = now

    # ----- entry points -----------------------------------------------------------------

    def waiting_workflow_ids(self) -> list[uuid.UUID]:
        """Workflows whose Draft MR waits for people, oldest sync first."""
        rows = self._db.execute(
            select(Workflow.workflow_id, MrSyncState.last_synced_at)
            .outerjoin(MrSyncState, MrSyncState.workflow_id == Workflow.workflow_id)
            .where(Workflow.current_state == WorkflowState.AWAITING_HUMAN_REVIEW)
            .order_by(MrSyncState.last_synced_at.asc().nullsfirst())
            .limit(MAX_SYNC_BATCH)
        ).all()
        return [r[0] for r in rows]

    def sync_all(self, workflow_ids: Iterable[uuid.UUID] | None = None) -> list[SyncResult]:
        ids = list(workflow_ids) if workflow_ids is not None else self.waiting_workflow_ids()
        results: list[SyncResult] = []
        for workflow_id in ids:
            try:
                results.append(self.sync(workflow_id))
            except Exception as exc:  # noqa: BLE001 - one workflow must not stop the others
                self._db.rollback()
                logger.exception("MR sync of %s failed", workflow_id)
                results.append(
                    SyncResult(workflow_id, SyncOutcome.ERROR, detail=type(exc).__name__)
                )
        return results

    def sync(self, workflow_id: uuid.UUID) -> SyncResult:
        workflow = self._db.scalars(
            select(Workflow)
            .where(Workflow.workflow_id == workflow_id)
            .with_for_update(skip_locked=True)
        ).first()
        if workflow is None:
            return SyncResult(workflow_id, SyncOutcome.SKIPPED, detail="missing or being synced")
        if workflow.current_state is not WorkflowState.AWAITING_HUMAN_REVIEW:
            self._db.rollback()  # release the row lock
            return SyncResult(
                workflow_id,
                SyncOutcome.SKIPPED,
                detail=f"the workflow is in {workflow.current_state}",
            )
        mr_artefact = self._latest_mr_artefact(workflow_id)
        if mr_artefact is None:
            self._db.rollback()
            return SyncResult(workflow_id, SyncOutcome.SKIPPED, detail="no merge request record")
        content = mr_artefact.content
        mr_iid = int(content.get("mr_iid") or 0)
        branch = str(content.get("source_branch") or "")
        factory_sha = str(content.get("commit_sha") or "")
        if mr_iid < 1 or not branch:
            self._db.rollback()
            return SyncResult(workflow_id, SyncOutcome.SKIPPED, detail="the MR record is partial")

        state = self._db.get(MrSyncState, workflow_id)
        if state is None:
            state = MrSyncState(workflow_id=workflow_id, mr_iid=mr_iid)
            self._db.add(state)
        state.mr_iid = mr_iid
        state.factory_head_sha = factory_sha or None
        state.pending_adoption = list(state.pending_adoption or [])
        state.consumed_trigger_note_ids = list(state.consumed_trigger_note_ids or [])
        state.last_seen_note_id = int(state.last_seen_note_id or 0)
        state.revision_rounds = int(state.revision_rounds or 0)
        url = str(content.get("mr_url") or "") or None

        try:
            gitlab = self._gitlab_for(workflow_id)
        except Exception as exc:  # noqa: BLE001 - a removed connection, missing tokens, bad .env
            reason = default_redactor.redact(f"repository settings: {exc}")[:500]
            return self._failed(state, url, reason)
        wid = str(workflow_id)
        try:
            mr = gitlab.get_mr_status(wid, mr_iid)
            mismatch = _not_our_mr(mr, url, branch)
            if mismatch is not None:
                return self._failed(state, url, mismatch)
            state.mr_state = mr.state
            if mr.state == "merged":
                return self._finish(workflow, state, mr, url, merged=True)
            if mr.state == "closed":
                return self._finish(workflow, state, mr, url, merged=False)
            result = self._read_open_mr(gitlab, workflow, state, mr, branch, url)
        except GitLabIntegrationError as exc:
            return self._failed(state, url, f"{exc.category.value}: {exc.message}"[:500])
        state.last_error = None
        state.last_synced_at = self._now()
        self._db.commit()
        return result

    def _failed(self, state: MrSyncState, url: str | None, reason: str) -> SyncResult:
        """Store why nothing was read; the workflow itself is left as it was."""
        state.last_error = reason
        state.last_synced_at = self._now()
        self._db.commit()
        return SyncResult(
            state.workflow_id, SyncOutcome.ERROR, mr_iid=state.mr_iid, mr_url=url, detail=reason
        )

    # ----- reading an open MR -----------------------------------------------------------

    def _read_open_mr(
        self,
        gitlab: MrGitLab,
        workflow: Workflow,
        state: MrSyncState,
        mr: MrApiInfo,
        branch: str,
        url: str | None,
    ) -> SyncResult:
        wid = str(workflow.workflow_id)
        result = SyncResult(
            workflow.workflow_id,
            SyncOutcome.UPDATED,
            mr_iid=state.mr_iid,
            mr_url=url,
            mr_state=mr.state,
        )
        try:
            pipeline = gitlab.latest_pipeline_for_branch(wid, branch)
        except GitLabIntegrationError:
            pipeline = None  # the pipeline is a courtesy; its failure never fails the sync
        state.pipeline_status = pipeline.status if pipeline is not None else None
        result.pipeline_status = state.pipeline_status

        self._read_branch(gitlab, workflow, state, mr, branch, result)
        self._read_threads(gitlab, workflow, state, result)
        result.open_threads = len(self.actionable_threads(workflow.workflow_id))
        return result

    def _read_branch(
        self,
        gitlab: MrGitLab,
        workflow: Workflow,
        state: MrSyncState,
        mr: MrApiInfo,
        branch: str,
        result: SyncResult,
    ) -> None:
        state.remote_head_sha = mr.head_sha
        factory_sha = state.factory_head_sha
        if not mr.head_sha or not factory_sha or mr.head_sha == factory_sha:
            state.pending_adoption = []
            state.diverged = False
        else:
            history = gitlab.list_branch_commits_since(
                str(workflow.workflow_id), branch, factory_sha
            )
            if history.descends_from_base:
                state.pending_adoption = [
                    {"sha": c.sha, "author": c.author_name, "title": c.title}
                    for c in history.commits
                ]
                state.diverged = False
            else:
                state.pending_adoption = []
                state.diverged = True
        result.pending_commits = len(state.pending_adoption)
        result.diverged = bool(state.diverged)

    def _read_threads(
        self, gitlab: MrGitLab, workflow: Workflow, state: MrSyncState, result: SyncResult
    ) -> None:
        wid = str(workflow.workflow_id)
        discussions = gitlab.list_mr_review_discussions(wid, state.mr_iid)
        bots = gitlab.credential_user_ids(wid)
        levels: dict[int, int] = {}

        def allowed(author_id: int | None) -> bool:
            if author_id is None or author_id in bots:
                return False
            if author_id not in levels:
                levels[author_id] = gitlab.member_access_level(wid, author_id)
            return levels[author_id] >= MIN_ACCESS_LEVEL

        rows = {
            t.discussion_id: t
            for t in self._db.scalars(
                select(MrFeedbackThread).where(MrFeedbackThread.workflow_id == workflow.workflow_id)
            )
        }
        highest = state.last_seen_note_id
        consumed = {int(x) for x in state.consumed_trigger_note_ids}
        for discussion in discussions:
            humans = [
                n
                for n in discussion.notes
                if not n.system and allowed(n.author_id)  # also drops our own accounts
            ]
            result.ignored_notes += sum(1 for n in discussion.notes if not n.system) - len(humans)
            highest = max([highest, *(n.note_id for n in discussion.notes)])
            for note in humans:
                if is_revise_command(note.body) and note.note_id not in consumed:
                    state.pending_revise = {
                        "note_id": note.note_id,
                        "author": note.author_username,
                    }
            if not humans or not _is_resolvable(discussion):
                continue
            first = discussion.notes[0]
            if first not in humans:
                continue  # a thread a stranger or the factory started is not review feedback
            if all(is_revise_command(n.body) for n in humans):
                continue  # the command alone is not a comment to act on
            last_note_id = max(n.note_id for n in humans)
            resolved = _thread_resolved(discussion)
            row = rows.get(discussion.discussion_id)
            if row is None:
                row = MrFeedbackThread(
                    workflow_id=workflow.workflow_id,
                    discussion_id=discussion.discussion_id,
                    first_note_id=first.note_id,
                    last_human_note_id=last_note_id,
                    author=first.author_username or "unknown",
                    file_path=first.file_path,
                    line=first.line,
                    body=scrub_comment(self._thread_text(humans)) or "(empty comment)",
                    resolved=resolved,
                    status=THREAD_SEEN,
                )
                self._db.add(row)
                result.new_threads += 1
            else:
                if last_note_id > row.last_human_note_id:
                    row.last_human_note_id = last_note_id
                    row.body = scrub_comment(self._thread_text(humans)) or row.body
                    if row.status in (THREAD_ADDRESSED, THREAD_NEEDS_HUMAN):
                        row.status = THREAD_SEEN  # the reviewer answered: look again
                row.resolved = resolved
        if state.pending_revise and int(state.pending_revise.get("note_id", 0)) in consumed:
            state.pending_revise = None
        state.last_seen_note_id = highest
        if state.pending_revise:
            result.revise_requested_by = str(state.pending_revise.get("author") or "someone")
        self._db.flush()

    @staticmethod
    def _thread_text(notes: list[Any]) -> str:
        """The thread as one text: each person's notes in order, the revise command left out."""
        parts = [
            f"{n.author_username}: {n.body.strip()}" for n in notes if not is_revise_command(n.body)
        ]
        return "\n\n".join(parts)

    # ----- merged or closed -------------------------------------------------------------

    def _finish(
        self,
        workflow: Workflow,
        state: MrSyncState,
        mr: MrApiInfo,
        url: str | None,
        *,
        merged: bool,
    ) -> SyncResult:
        target = WorkflowState.MR_MERGED if merged else WorkflowState.MR_CLOSED
        changed_after = bool(
            mr.head_sha and state.factory_head_sha and mr.head_sha != state.factory_head_sha
        ) or self._adopted_commits(workflow.workflow_id)
        machine = WorkflowStateMachine(
            [make_audit_listener(self._db, actor_id=ACTOR_ID, extra_metadata={"mr_iid": mr.iid})]
        )
        try:
            machine.transition(self._db, workflow, target)
        except InvalidWorkflowTransitionError as exc:
            state.last_error = str(exc)[:500]
            self._db.commit()
            return SyncResult(
                workflow.workflow_id, SyncOutcome.ERROR, mr_iid=mr.iid, mr_url=url, detail=str(exc)
            )
        verdict = ("merged_with_fixes" if changed_after else "merged") if merged else "rejected"
        feedback_id: str | None = None
        try:
            artefact = record_feedback(
                self._db,
                workflow.workflow_id,
                actor="gitlab-sync",
                verdict=verdict,
                note=(
                    f"Recorded from GitLab: MR !{mr.iid} was "
                    f"{'merged' if merged else 'closed without merging'}"
                    + (
                        "; people changed the branch after the factory's last commit."
                        if changed_after
                        else "."
                    )
                ),
                actor_type=AuditActorType.SYSTEM,
            )
            feedback_id = str(artefact.artefact_id)
        except FeedbackError as exc:
            logger.warning("no outcome record for %s: %s", workflow.workflow_id, exc)
        state.last_synced_at = self._now()
        state.last_error = None
        state.pending_adoption = []
        state.pending_revise = None
        self._audit.record(
            workflow_id=workflow.workflow_id,
            event_type=AuditEventType.MR_OUTCOME_RECORDED,
            actor_type=AuditActorType.SYSTEM,
            actor_id=ACTOR_ID,
            metadata={
                "event": "mr_outcome_recorded",
                "mr_iid": mr.iid,
                "outcome": "merged" if merged else "closed",
                "verdict": verdict,
                "changed_after_factory": changed_after,
                "revision_rounds": state.revision_rounds,
                "factory_head_sha": state.factory_head_sha,
                "final_head_sha": mr.head_sha,
                "human_feedback_id": feedback_id,
            },
        )
        self._db.commit()
        return SyncResult(
            workflow.workflow_id,
            SyncOutcome.MERGED if merged else SyncOutcome.CLOSED,
            mr_iid=mr.iid,
            mr_url=url,
            mr_state=mr.state,
            changed=True,
        )

    def _adopted_commits(self, workflow_id: uuid.UUID) -> bool:
        """True when a revision round was built on commits people pushed: the factory's later
        commit then contains their changes, so the head alone would not show them."""
        return (
            self._db.scalar(
                select(AuditEvent.event_id)
                .where(
                    AuditEvent.workflow_id == workflow_id,
                    AuditEvent.event_type == AuditEventType.MR_EXTERNAL_COMMIT_ADOPTED,
                )
                .limit(1)
            )
            is not None
        )

    # ----- what the rest of the factory reads and writes --------------------------------

    def _latest_mr_artefact(self, workflow_id: uuid.UUID) -> Artefact | None:
        rows = [
            a
            for a in self._artefacts.get_for_workflow(workflow_id)
            if a.type is ArtefactType.MERGE_REQUEST
        ]
        if not rows:
            return None
        return self._artefacts.get_latest_version(rows[0].artefact_id)

    def actionable_threads(self, workflow_id: uuid.UUID) -> list[MrFeedbackThread]:
        """Unresolved threads no round has answered yet, oldest first."""
        return list(
            self._db.scalars(
                select(MrFeedbackThread)
                .where(
                    MrFeedbackThread.workflow_id == workflow_id,
                    MrFeedbackThread.status == THREAD_SEEN,
                    MrFeedbackThread.resolved.is_(False),
                )
                .order_by(MrFeedbackThread.first_note_id)
            )
        )

    def threads(self, workflow_id: uuid.UUID) -> list[MrFeedbackThread]:
        return list(
            self._db.scalars(
                select(MrFeedbackThread)
                .where(MrFeedbackThread.workflow_id == workflow_id)
                .order_by(MrFeedbackThread.first_note_id)
            )
        )

    def sync_state(self, workflow_id: uuid.UUID) -> MrSyncState | None:
        return self._db.get(MrSyncState, workflow_id)


__all__ = [
    "ACTOR_ID",
    "MIN_ACCESS_LEVEL",
    "REVISE_COMMAND",
    "MrGitLab",
    "MrLifecycleService",
    "SyncOutcome",
    "SyncResult",
    "is_revise_command",
    "scrub_comment",
]
