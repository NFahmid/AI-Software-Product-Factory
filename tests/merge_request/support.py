"""Builders for the Draft merge request tests: a workflow in ``REVIEW_PASSED`` and a mock GitLab."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.integrations.gitlab import (
    BranchReadiness,
    MergeRequestInfo,
    RepositoryNotFoundError,
)
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.engineer.run_models import RepositoryConfig
from gtaf_factory.orchestrator.merge_request import DraftMergeRequestService
from gtaf_factory.sandbox.models import SandboxStatus
from tests.review.support import HEAD_SHA, ReviewWorld, changes_required_findings, dumps, findings
from tests.validation_engine.support import record_ci, sandbox_result, set_state

BRANCH = "ai-factory/US-001-1"
MR_URL = "https://gitlab.example.com/group/proj/-/merge_requests/7"
FAILING_TEST = sandbox_result(SandboxStatus.FAILED, exit_code=1, stderr="1 failed")


def review_world(
    db: Session,
    *,
    decision: str | None = "passed",
    state: WorkflowState = WorkflowState.REVIEW_PASSED,
    ci_outcomes: dict | None = None,
    ci_rerun_outcomes: dict | None = None,
    run_content: dict[str, Any] | None = None,
) -> ReviewWorld:
    """A workflow with story, design, engineering run, CI result and (unless ``decision`` is
    None) a stored review of that run, put straight into ``state``."""
    content = {"branch": BRANCH, **(run_content or {})}
    world = ReviewWorld(db, ci_outcomes=ci_outcomes, run_content=content)
    if decision is not None:
        assert decision in ("passed", "changes_required")
        answer = findings("passed") if decision == "passed" else changes_required_findings()
        service, _llm, _source = world.service([dumps(answer)])
        service.run(world.workflow_id)
    if ci_rerun_outcomes is not None:
        # CI ran again for the same iteration after the review (the newest result is the one
        # that counts) and a required check failed
        record_ci(db, world.workflow, world.run, 1, outcomes=ci_rerun_outcomes)
    set_state(db, world.workflow, state)
    # what the review step wrote when it routed the workflow here
    CheckpointService(db).create(world.workflow_id, state, iteration_count=0)
    db.commit()  # the set-up is durable, as a real workflow's state is: a failure rolls back to it
    return world


def repository(base_branch: str = "main", name: str = "owner/demo") -> RepositoryConfig:
    return RepositoryConfig(name=name, base_branch=base_branch)


class MockGitLab:
    """The three calls ``DraftMergeRequestService`` makes, answered from fields a test sets.

    A test can queue an exception per method (``fail["create"] = [NetworkError(...)]``): each
    call raises the next queued one, and behaves normally once the queue is empty.
    """

    def __init__(self, *, head_sha: str = HEAD_SHA, commits_ahead: int = 2) -> None:
        self.source_exists = True
        self.head_sha: str | None = head_sha
        self.commits_ahead = commits_ahead
        #: ahead-of-target counts for particular targets (default: ``commits_ahead``)
        self.ahead_of: dict[str, int] = {}
        #: branches that exist in the repository, with their head (the target branches; the
        #: feature branch is described by ``source_exists``/``head_sha``)
        self.branches: dict[str, str] = {"main": "f" * 40}
        self.draft = True
        self.open_mrs: list[MergeRequestInfo] = []
        self.created: list[MergeRequestInfo] = []
        self.create_calls: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self.fail: dict[str, list[Exception]] = {}

    def _maybe_fail(self, name: str) -> None:
        self.calls.append(name)
        queue = self.fail.get(name)
        if queue:
            raise queue.pop(0)

    #: The project's own pipeline a test wants reported (``None``: GitLab ran none). Reading it
    #: is not recorded in ``calls``, so the call-order tests of the step are unchanged.
    pipeline: Any = None

    def latest_pipeline_for_branch(self, workflow_id: str, branch: str) -> Any:
        queue = self.fail.get("pipeline")
        if queue:
            raise queue.pop(0)
        return self.pipeline

    def compare_branch_to_target(
        self, workflow_id: str, source_branch: str, target_branch: str
    ) -> BranchReadiness:
        self._maybe_fail("compare")
        return BranchReadiness(
            source_branch=source_branch,
            target_branch=target_branch,
            source_exists=self.source_exists,
            head_sha=self.head_sha if self.source_exists else None,
            commits_ahead=(
                self.ahead_of.get(target_branch, self.commits_ahead) if self.source_exists else 0
            ),
        )

    def get_remote_ref_sha(self, workflow_id: str, ref: str) -> str:
        self._maybe_fail("ref")
        if ref not in self.branches:
            raise RepositoryNotFoundError("GitLab resource not found during get_branch")
        return self.branches[ref]

    def find_open_mrs_for_branch(
        self, workflow_id: str, source_branch: str
    ) -> list[MergeRequestInfo]:
        self._maybe_fail("find")
        pool = [*self.open_mrs, *self.created]
        return [m for m in pool if m.source_branch == source_branch]

    def create_draft_merge_request(
        self,
        workflow_id: str,
        source_branch: str,
        title: str,
        description: str,
        target_branch: str | None = None,
    ) -> MergeRequestInfo:
        self._maybe_fail("create")
        self.create_calls.append(
            {
                "workflow_id": workflow_id,
                "source_branch": source_branch,
                "title": title,
                "description": description,
                "target_branch": target_branch,
            }
        )
        mr = existing_mr(
            iid=7 + len(self.created),
            source=source_branch,
            target=target_branch or "?",
            draft=self.draft,
            title=title,
            length=len(description),
            reused=False,
        )
        self.created.append(mr)
        return mr


def existing_mr(
    *,
    iid: int = 3,
    source: str = BRANCH,
    target: str = "main",
    draft: bool = True,
    title: str = "Draft: [AI Factory Bot] : Reschedule a missed session",
    length: int = 100,
    reused: bool = True,
) -> MergeRequestInfo:
    return MergeRequestInfo(
        iid=iid,
        url=f"https://gitlab.example.com/group/proj/-/merge_requests/{iid}",
        state="opened",
        draft=draft,
        source_branch=source,
        target_branch=target,
        title=title,
        description_length=length,
        reused=reused,
    )


def make_service(
    db: Session,
    gitlab: MockGitLab | None = None,
    *,
    repo: RepositoryConfig | None | str = "default",
    policy: Any = None,
) -> tuple[DraftMergeRequestService, MockGitLab]:
    from tests.policy_support import make_engine

    gitlab = gitlab or MockGitLab()
    config = repository() if repo == "default" else repo
    service = DraftMergeRequestService(
        db,
        gitlab,
        repository=config,  # type: ignore[arg-type]
        policy=policy or make_engine(),
    )
    return service, gitlab
