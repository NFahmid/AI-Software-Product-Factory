"""Resume after an interruption during Draft MR creation (row "Draft MR creation" of the contract).

GitLab creates the merge request first; the artefact, the state change and the checkpoint commit
afterwards. A process that dies in between leaves an MR on GitLab that the factory has no record
of. Resume must find it by its source branch and adopt it, never create a second one. The mocked
GitLab object outlives the "process" (it stands for GitLab itself); the service is rebuilt.
Verified with a mocked GitLab; real PostgreSQL.
"""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.merge_request.service import MrOutcome
from tests.merge_request.support import MockGitLab, make_service, review_world
from tests.recovery.test_stage_recovery import KILLS, SimulatedKill, process_died


def mr_artefacts(db: Session, world) -> list:  # type: ignore[no-untyped-def]
    rows = ArtefactService(db).get_for_workflow(world.workflow_id)
    return [a for a in rows if a.type is ArtefactType.MERGE_REQUEST]


def die_after_gitlab_created_it(gitlab: MockGitLab, error: BaseException) -> None:
    """The MR is really created on GitLab, then the process dies before recording it."""
    original = gitlab.create_draft_merge_request

    def create(*args, **kwargs):  # type: ignore[no-untyped-def]
        original(*args, **kwargs)
        raise error

    gitlab.create_draft_merge_request = create  # type: ignore[method-assign]


@pytest.mark.parametrize("how", sorted(KILLS))
def test_an_mr_created_just_before_the_interruption_is_adopted_not_duplicated(
    db: Session, how: str
) -> None:
    world = review_world(db)
    db.commit()  # the world exists before the interrupted request
    gitlab = MockGitLab()
    die_after_gitlab_created_it(gitlab, KILLS[how])
    service, _ = make_service(db, gitlab)

    with pytest.raises((SimulatedKill, RuntimeError)):  # the stage dies; nothing handles it
        service.create(world.workflow_id)
    process_died(db)  # the connection of the dead process goes away
    assert len(gitlab.created) == 1  # GitLab has the MR ...
    assert mr_artefacts(db, world) == []  # ... the factory has no record of it
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.REVIEW_PASSED

    # a fresh orchestrator: new service, the same GitLab
    gitlab.create_draft_merge_request = MockGitLab.create_draft_merge_request.__get__(gitlab)  # type: ignore[method-assign]
    fresh, _ = make_service(db, gitlab)
    result = fresh.run(world.workflow_id)

    assert result.outcome is MrOutcome.ADOPTED  # the one GitLab already has
    assert len(gitlab.created) == 1  # no second merge request on GitLab
    (artefact,) = mr_artefacts(db, world)
    assert artefact.content["adopted_existing"] is True  # the existing one was found and recorded
    assert artefact.content["mr_iid"] == gitlab.created[0].iid and artefact.content["draft"] is True
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.AWAITING_HUMAN_REVIEW


def test_running_the_step_again_after_it_finished_creates_nothing_more(db: Session) -> None:
    world = review_world(db)
    service, gitlab = make_service(db)
    first = service.run(world.workflow_id)
    assert first.outcome is MrOutcome.CREATED

    fresh, _ = make_service(db, gitlab)
    again = fresh.run(world.workflow_id)

    assert len(gitlab.created) == 1 and len(mr_artefacts(db, world)) == 1
    assert again.to_state is WorkflowState.AWAITING_HUMAN_REVIEW
