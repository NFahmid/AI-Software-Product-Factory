"""A workflow whose Draft MR waits for people, and a fake GitLab that answers the lifecycle reads."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.integrations.gitlab.api_client import (
    BranchCommitInfo,
    MrApiInfo,
    MrDiscussion,
    MrNoteInfo,
    PipelineApiInfo,
)
from gtaf_factory.integrations.gitlab.errors import GitLabIntegrationError
from gtaf_factory.integrations.gitlab.service import BranchHistory
from tests.merge_request.support import BRANCH, MR_URL, MockGitLab, make_service, review_world
from tests.review.support import HEAD_SHA, ReviewWorld

BOT_ID = 900
DEV_ID = 31
OWNER_ID = 32
REPORTER_ID = 33
STRANGER_ID = 34
HUMAN_SHA = "b" * 40
NOW = datetime(2026, 12, 2, tzinfo=UTC)


def awaiting_world(db: Session, **run_content: Any) -> ReviewWorld:
    """A workflow in ``AWAITING_HUMAN_REVIEW`` with its ``MERGE_REQUEST`` artefact (MR !7)."""
    world = review_world(db, run_content=run_content or None)
    service, _gitlab = make_service(db, MockGitLab())
    service.run(world.workflow_id)
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.AWAITING_HUMAN_REVIEW
    return world


def note(
    note_id: int,
    body: str,
    *,
    author_id: int = DEV_ID,
    username: str | None = None,
    system: bool = False,
    resolvable: bool = True,
    resolved: bool = False,
    path: str | None = "src/app.py",
    line: int | None = 12,
) -> MrNoteInfo:
    return MrNoteInfo(
        note_id=note_id,
        author_id=author_id,
        author_username=username or f"user{author_id}",
        body=body,
        created_at=NOW,
        system=system,
        file_path=path if resolvable else None,
        line=line if resolvable else None,
        resolvable=resolvable,
        resolved=resolved,
    )


def discussion(discussion_id: str, *notes: MrNoteInfo) -> MrDiscussion:
    return MrDiscussion(discussion_id=discussion_id, notes=tuple(notes))


class FakeMrGitLab:
    """What ``MrLifecycleService`` reads, answered from fields a test sets."""

    def __init__(self) -> None:
        self.state = "opened"
        self.web_url: str | None = None
        self.source_branch = BRANCH
        self.head_sha: str | None = HEAD_SHA
        self.labels: tuple[str, ...] = ()
        self.discussions: list[MrDiscussion] = []
        self.levels: dict[int, int] = {DEV_ID: 30, OWNER_ID: 50, REPORTER_ID: 20, STRANGER_ID: 0}
        self.bots = frozenset({BOT_ID})
        self.history = BranchHistory(commits=(), descends_from_base=True)
        self.pipeline: PipelineApiInfo | None = None
        self.fail: GitLabIntegrationError | None = None
        self.replies: list[dict[str, Any]] = []
        self.calls: list[str] = []

    def get_mr_status(self, workflow_id: str, mr_iid: int) -> MrApiInfo:
        self.calls.append("status")
        if self.fail is not None:
            raise self.fail
        return MrApiInfo(
            iid=mr_iid,
            web_url=self.web_url or MR_URL,
            state=self.state,
            draft=True,
            source_branch=self.source_branch,
            target_branch="main",
            title="t",
            description_length=1,
            head_sha=self.head_sha,
            labels=self.labels,
        )

    def list_mr_review_discussions(self, workflow_id: str, mr_iid: int) -> list[MrDiscussion]:
        self.calls.append("discussions")
        return list(self.discussions)

    def list_branch_commits_since(
        self, workflow_id: str, branch: str, base_sha: str
    ) -> BranchHistory:
        self.calls.append("commits")
        return self.history

    def member_access_level(self, workflow_id: str, user_id: int) -> int:
        return self.levels.get(user_id, 0)

    def credential_user_ids(self, workflow_id: str) -> frozenset[int]:
        return self.bots

    def latest_pipeline_for_branch(self, workflow_id: str, branch: str) -> PipelineApiInfo | None:
        return self.pipeline

    def reply_to_mr_discussion(
        self, workflow_id: str, mr_iid: int, discussion_id: str, body: str
    ) -> int:
        self.replies.append({"discussion_id": discussion_id, "body": body})
        return 1000 + len(self.replies)


def human_commit(sha: str = HUMAN_SHA, parent: str = HEAD_SHA) -> BranchCommitInfo:
    return BranchCommitInfo(sha=sha, parent_ids=(parent,), author_name="Dana Dev", title="fixup")
