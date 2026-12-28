"""``DraftMergeRequestService``: the gate, the target, the Draft flag, idempotency, failures.

Real database, real artefact store, real CI gate and state machine; GitLab is a mock
(``tests/merge_request/support.py``). Nothing here reaches a real repository.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.database.models.checkpoint import CheckpointStatus
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.integrations.gitlab import (
    AuthenticationFailedError,
    GitConflictError,
    NetworkError,
)
from gtaf_factory.integrations.gitlab import PolicyViolationError as GitLabPolicyViolation
from gtaf_factory.orchestrator.artefacts import ArtefactService
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.merge_request import MergeRequestError, MrFailureCategory, MrOutcome
from gtaf_factory.schemas.merge_request import MergeRequestArtefact
from tests.merge_request.support import (
    BRANCH,
    FAILING_TEST,
    MockGitLab,
    existing_mr,
    make_service,
    repository,
    review_world,
)
from tests.policy_support import mutated_engine
from tests.review.support import HEAD_SHA
from tests.validation_engine.support import set_state

C = MrFailureCategory


def events(db: Session, workflow_id: uuid.UUID, kind: AuditEventType, name: str | None = None):
    found = [e for e in AuditService(db).list_for_workflow(workflow_id) if e.event_type is kind]
    if name is not None:
        found = [e for e in found if (e.event_metadata or {}).get("event") == name]
    return found


def mr_artefacts(db: Session, workflow_id: uuid.UUID):
    rows = ArtefactService(db).get_for_workflow(workflow_id)
    return [a for a in rows if a.type is ArtefactType.MERGE_REQUEST]


def refuse(service, world, category: MrFailureCategory) -> MergeRequestError:
    with pytest.raises(MergeRequestError) as exc:
        service.create(world.workflow_id)
    assert exc.value.category is category, exc.value
    return exc.value


def assert_untouched(db: Session, world, gitlab: MockGitLab, state=WorkflowState.REVIEW_PASSED):
    db.refresh(world.workflow)
    assert world.workflow.current_state is state
    assert mr_artefacts(db, world.workflow_id) == []
    assert "create" not in gitlab.calls


# ----- the happy path ---------------------------------------------------------------------------


def test_a_workflow_in_review_passed_gets_a_draft_mr_and_ends_awaiting_human_review(db):
    world = review_world(db)
    service, gitlab = make_service(db)

    result = service.create(world.workflow_id)

    assert result.outcome is MrOutcome.CREATED
    assert (result.from_state, result.to_state) == (
        WorkflowState.REVIEW_PASSED,
        WorkflowState.AWAITING_HUMAN_REVIEW,
    )
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.AWAITING_HUMAN_REVIEW
    (call,) = gitlab.create_calls
    assert call["source_branch"] == BRANCH and call["target_branch"] == "main"
    assert call["title"] == "Draft: [AI Factory Bot] : Reschedule a missed session"
    assert call["description"].startswith("> **⚠️ AI-generated merge request.**")
    assert "verify the changes carefully" in call["description"].split("\n\n")[0]
    assert "## Summary" in call["description"]


def test_the_mr_artefact_records_the_mr_and_links_its_parents(db):
    world = review_world(db)
    service, gitlab = make_service(db)

    result = service.create(world.workflow_id)

    (artefact,) = mr_artefacts(db, world.workflow_id)
    content = MergeRequestArtefact.model_validate(artefact.content)
    assert (content.mr_iid, content.draft, content.adopted_existing) == (7, True, False)
    assert (content.source_branch, content.target_branch) == (BRANCH, "main")
    assert content.commit_sha == HEAD_SHA and content.repository == "owner/demo"
    assert content.mr_url.endswith("/merge_requests/7")
    from gtaf_factory.orchestrator.merge_request import description_hash

    assert content.description_hash == description_hash(gitlab.create_calls[0]["description"])
    review = next(
        a
        for a in ArtefactService(db).get_for_workflow(world.workflow_id)
        if a.type is ArtefactType.REVIEW_REPORT
    )
    assert artefact.parent_ids == [str(review.artefact_id), str(world.run.artefact_id)]
    assert content.source_review_id == str(review.artefact_id)
    assert content.source_engineering_run_id == str(world.run.artefact_id)
    assert content.source_ci_result_id == str(world.ci.artefact_id)
    assert content.source_story_id == str(world.story.artefact_id)
    assert content.source_design_id == str(world.design.artefact_id)
    assert (artefact.version, str(artefact.artefact_id)) == (1, result.artefact_id)
    # the workflow's last checkpoint is the new state, referencing the MR
    final = [
        c
        for c in CheckpointService(db).list_for_workflow(world.workflow_id)
        if c.state is WorkflowState.AWAITING_HUMAN_REVIEW
    ]
    assert len(final) == 1 and str(artefact.id) in final[0].artefact_refs
    assert final[0].status is CheckpointStatus.VALID


def test_every_step_is_audited(db):
    world = review_world(db)
    service, _ = make_service(db)

    service.create(world.workflow_id)

    (passed,) = events(db, world.workflow_id, AuditEventType.MR_CREATION, "mr_gate_passed")
    assert passed.event_metadata["source_branch"] == BRANCH
    (created,) = events(db, world.workflow_id, AuditEventType.MR_CREATED, "draft_mr_created")
    meta = created.event_metadata
    assert (meta["mr_iid"], meta["draft"], meta["target_branch"]) == (7, True, "main")
    moves = [
        (e.event_metadata["from_state"], e.event_metadata["to_state"])
        for e in events(db, world.workflow_id, AuditEventType.STATE_TRANSITIONED)
    ]
    assert moves[-2:] == [
        ("REVIEW_PASSED", "DRAFT_MR_CREATED"),
        ("DRAFT_MR_CREATED", "AWAITING_HUMAN_REVIEW"),
    ]
    assert not events(db, world.workflow_id, AuditEventType.FAILURE)


# ----- the gate ---------------------------------------------------------------------------------


def test_failed_required_checks_block_it_even_though_the_review_passed(db):
    world = review_world(db, decision="passed", ci_rerun_outcomes={"npm test": FAILING_TEST})
    service, gitlab = make_service(db)

    error = refuse(service, world, C.CI_GATE_NOT_PASSED)

    assert not error.retryable
    assert_untouched(db, world, gitlab)
    assert gitlab.calls == []  # nothing was asked of GitLab
    (event,) = events(db, world.workflow_id, AuditEventType.MR_CREATION, "mr_gate_failed")
    assert event.event_metadata["category"] == "CI_GATE_NOT_PASSED"


@pytest.mark.parametrize("decision", ["changes_required", None])
def test_a_review_that_did_not_pass_blocks_it(db, decision):
    world = review_world(db, decision=decision)
    service, gitlab = make_service(db)

    refuse(service, world, C.REVIEW_NOT_PASSED)

    assert_untouched(db, world, gitlab)


def test_a_passing_review_of_an_older_engineering_run_does_not_count(db):
    world = review_world(db, decision="passed")
    newer = world.add_engineering_run(2, branch=BRANCH, commit_sha="b" * 40)
    from tests.validation_engine.support import record_ci

    record_ci(db, world.workflow, newer, 2)  # a CI result for the new run, but no new review
    service, gitlab = make_service(db)

    error = refuse(service, world, C.REVIEW_NOT_PASSED)

    assert "current engineering run" in error.message
    assert_untouched(db, world, gitlab)


@pytest.mark.parametrize(
    "state",
    [WorkflowState.REVIEW_RUNNING, WorkflowState.CANCELLED],
)
def test_a_workflow_in_the_wrong_state_is_refused(db, state):
    world = review_world(db, state=state)
    service, gitlab = make_service(db)

    refuse(service, world, C.INVALID_WORKFLOW_STATE)

    assert_untouched(db, world, gitlab, state=state)
    assert gitlab.calls == []


def test_a_branch_with_no_commit_ahead_of_the_target_is_refused(db):
    world = review_world(db)
    service, gitlab = make_service(db, MockGitLab(commits_ahead=0))

    refuse(service, world, C.NO_COMMITS_AHEAD)

    assert_untouched(db, world, gitlab)


def test_a_branch_that_is_not_on_the_remote_is_refused(db):
    world = review_world(db)
    gitlab = MockGitLab()
    gitlab.source_exists = False
    service, _ = make_service(db, gitlab)

    refuse(service, world, C.BRANCH_NOT_FOUND)

    assert_untouched(db, world, gitlab)


def test_a_branch_that_moved_since_the_review_is_refused(db):
    world = review_world(db)
    service, gitlab = make_service(db, MockGitLab(head_sha="c" * 40))

    refuse(service, world, C.BRANCH_HEAD_MISMATCH)

    assert_untouched(db, world, gitlab)


@pytest.mark.parametrize("branch", ["feature/x", "ai-factory/US-002-other-story"])
def test_only_the_factorys_own_story_branch_is_accepted(db, branch):
    world = review_world(db, run_content={"branch": branch})
    service, gitlab = make_service(db)

    refuse(service, world, C.INVALID_BRANCH_NAME)

    assert_untouched(db, world, gitlab)


def test_a_run_without_a_pushed_commit_is_refused(db):
    world = review_world(db, run_content={"commit_sha": None})
    service, gitlab = make_service(db)

    refuse(service, world, C.INPUT_ARTEFACT_ERROR)

    assert_untouched(db, world, gitlab)


def test_every_reason_is_reported_not_only_the_first(db):
    world = review_world(
        db, decision="changes_required", ci_rerun_outcomes={"npm test": FAILING_TEST}
    )
    service, _ = make_service(db)

    error = refuse(service, world, C.CI_GATE_NOT_PASSED)

    assert [r["category"] for r in error.details["reasons"]] == [
        "CI_GATE_NOT_PASSED",
        "REVIEW_NOT_PASSED",
    ]


def test_an_unknown_workflow_is_refused(db):
    service, _ = make_service(db)

    with pytest.raises(MergeRequestError) as exc:
        service.create(uuid.uuid4())

    assert exc.value.category is C.INVALID_WORKFLOW_STATE


# ----- the target branch --------------------------------------------------------------------------


def test_a_target_that_is_not_on_the_allowlist_is_rejected(db):
    world = review_world(
        db, run_content={"repository": {"name": "owner/demo", "base_branch": "production"}}
    )
    service, gitlab = make_service(db, repo=repository("production"), policy=dev_preferred(db))

    error = refuse(service, world, C.TARGET_BRANCH_NOT_ALLOWED)

    assert error.details["rule_id"] == "mr.target_not_allowed"
    assert_untouched(db, world, gitlab)
    assert gitlab.calls == ["ref"]  # only the read-only "is there a dev branch?" lookup


def test_a_newly_added_repositorys_base_branch_receives_the_mr_without_a_policy_edit(db):
    """A repository added with base ``master`` (not in the listed targets) gets its Draft MR."""
    world = review_world(
        db, run_content={"repository": {"name": "owner/demo", "base_branch": "master"}}
    )
    gitlab = MockGitLab()
    service, _ = make_service(
        db,
        gitlab,
        repo=repository("master"),
        policy=mutated_engine_with_targets(db, ["dev", "main"], repository_base=True),
    )

    service.create(world.workflow_id)

    assert gitlab.create_calls[0]["target_branch"] == "master"


def test_the_same_repository_is_refused_when_the_policy_switch_is_off(db):
    world = review_world(
        db, run_content={"repository": {"name": "owner/demo", "base_branch": "master"}}
    )
    gitlab = MockGitLab()
    service, _ = make_service(
        db,
        gitlab,
        repo=repository("master"),
        policy=mutated_engine_with_targets(db, ["dev", "main"], repository_base=False),
    )

    error = refuse(service, world, C.TARGET_BRANCH_NOT_ALLOWED)

    assert error.details["target_branch"] == "master"
    assert_untouched(db, world, gitlab)


def test_the_base_branch_rule_does_not_reach_the_preferred_branch(db):
    """Only the repository's own base is allowed implicitly: a preferred target is a listed one."""
    world = review_world(
        db, run_content={"repository": {"name": "owner/demo", "base_branch": "master"}}
    )
    gitlab = MockGitLab()
    gitlab.branches["dev"] = "d" * 40  # the repository has the preferred branch
    service, _ = make_service(
        db,
        gitlab,
        repo=repository("master"),
        policy=mutated_engine_with_targets(db, ["dev"], preferred="dev", repository_base=True),
    )

    service.create(world.workflow_id)

    assert gitlab.create_calls[0]["target_branch"] == "dev"  # listed, so used


def test_a_missing_repository_config_fails_with_a_clear_error_never_defaulting(db):
    world = review_world(db)
    service, gitlab = make_service(db, repo=None)

    error = refuse(service, world, C.TARGET_BRANCH_MISSING_CONFIG)

    assert "never defaults to main or master" in error.message
    assert_untouched(db, world, gitlab)


def test_the_target_must_be_the_branch_the_engineer_branched_from(db):
    world = review_world(db)  # the run recorded base_branch main
    service, gitlab = make_service(
        db,
        policy=mutated_engine_with_targets(db, ["main", "develop"]),
        repo=repository("develop"),
    )

    error = refuse(service, world, C.TARGET_BRANCH_MISMATCH)

    assert error.details["recorded_base_branch"] == "main"
    assert_untouched(db, world, gitlab)


def dev_preferred(db):
    """The policy these tests are about: MRs prefer a ``dev`` branch (the shipped policy prefers
    ``main``, so the preference is stated here, not inherited)."""
    return mutated_engine_with_targets(db, ["dev", "main"], preferred="dev")


def mutated_engine_with_targets(db, targets, preferred=None, *, repository_base=False):
    """A policy listing exactly ``targets``. ``repository_base``: also allow a repository's own
    base branch (the shipped policy does; these tests state it, strict by default)."""
    import tempfile
    from pathlib import Path

    def mutate(trees):
        branches = trees["security_policy.yaml"]["branches"]
        branches["allowed_mr_targets"] = targets
        branches["allow_repository_base_as_mr_target"] = repository_base
        if preferred is None:
            branches.pop("preferred_mr_target", None)
        else:
            branches["preferred_mr_target"] = preferred

    return mutated_engine(Path(tempfile.mkdtemp()), mutate)


# ----- the Draft flag ---------------------------------------------------------------------------


def test_if_gitlab_does_not_report_a_draft_it_is_a_failure_and_nothing_is_recorded(db):
    world = review_world(db)
    gitlab = MockGitLab()
    gitlab.draft = False
    service, _ = make_service(db, gitlab)

    error = refuse(service, world, C.MR_NOT_DRAFT)

    assert error.stage == "create" and not error.retryable
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.REVIEW_PASSED
    assert mr_artefacts(db, world.workflow_id) == []
    (failure,) = events(db, world.workflow_id, AuditEventType.FAILURE, "mr_creation_failed")
    assert failure.event_metadata["category"] == "MR_NOT_DRAFT"


def test_the_integration_layers_draft_check_is_a_failure_too(db):
    world = review_world(db)
    gitlab = MockGitLab()
    gitlab.fail["create"] = [
        GitLabPolicyViolation("merge request was created but is not a Draft", details={"iid": 9})
    ]
    service, _ = make_service(db, gitlab)

    refuse(service, world, C.MR_NOT_DRAFT)


# ----- idempotency ------------------------------------------------------------------------------


def test_a_second_call_returns_the_same_mr_and_creates_no_duplicate(db):
    world = review_world(db)
    service, gitlab = make_service(db)
    first = service.create(world.workflow_id)

    second = service.create(world.workflow_id)

    assert second.outcome is MrOutcome.ALREADY_RECORDED
    assert (second.iid, second.url, second.artefact_id) == (first.iid, first.url, first.artefact_id)
    assert len(gitlab.create_calls) == 1
    assert len(mr_artefacts(db, world.workflow_id)) == 1
    (hit,) = events(db, world.workflow_id, AuditEventType.MR_CREATION, "mr_duplicate_prevented")
    assert hit.event_metadata["found_in"] == "artefact"
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.AWAITING_HUMAN_REVIEW


def test_an_open_draft_mr_for_the_branch_is_adopted_instead_of_creating_another(db):
    world = review_world(db)
    gitlab = MockGitLab()
    gitlab.open_mrs.append(existing_mr(iid=3))
    service, _ = make_service(db, gitlab)

    result = service.create(world.workflow_id)

    assert result.outcome is MrOutcome.ADOPTED and result.iid == 3
    assert gitlab.create_calls == []
    (artefact,) = mr_artefacts(db, world.workflow_id)
    assert artefact.content["adopted_existing"] is True and artefact.content["mr_iid"] == 3
    (hit,) = events(db, world.workflow_id, AuditEventType.MR_CREATION, "mr_duplicate_prevented")
    assert hit.event_metadata["found_in"] == "gitlab"
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.AWAITING_HUMAN_REVIEW


def test_an_existing_mr_to_a_different_target_is_a_conflict_not_a_duplicate(db):
    world = review_world(db)
    gitlab = MockGitLab()
    gitlab.open_mrs.append(existing_mr(target="develop"))
    service, _ = make_service(db, gitlab)

    refuse(service, world, C.DUPLICATE_MR_CONFLICT)

    assert_untouched(db, world, gitlab)


def test_an_existing_mr_that_is_not_a_draft_is_left_alone(db):
    world = review_world(db)
    gitlab = MockGitLab()
    gitlab.open_mrs.append(existing_mr(draft=False, title="US-001: ready"))
    service, _ = make_service(db, gitlab)

    refuse(service, world, C.MR_NOT_DRAFT)

    assert_untouched(db, world, gitlab)


def test_a_crash_between_the_two_transitions_is_finished_by_the_next_call(db):
    world = review_world(db)
    service, gitlab = make_service(db)
    service.create(world.workflow_id)
    set_state(db, world.workflow, WorkflowState.DRAFT_MR_CREATED)  # as if it died half way
    db.commit()

    result = service.create(world.workflow_id)

    assert result.outcome is MrOutcome.ALREADY_RECORDED
    assert result.to_state is WorkflowState.AWAITING_HUMAN_REVIEW
    assert len(gitlab.create_calls) == 1


# ----- failures keep the state; only transient ones are retryable ---------------------------------


@pytest.mark.parametrize(
    ("error", "category", "retryable"),
    [
        (AuthenticationFailedError("401"), C.GITLAB_AUTH_FAILURE, False),
        (GitConflictError("409"), C.GIT_CONFLICT, False),
        (NetworkError("down"), C.NETWORK_ERROR, True),
    ],
)
def test_a_gitlab_failure_is_categorised_and_the_state_preserved(db, error, category, retryable):
    world = review_world(db)
    gitlab = MockGitLab()
    gitlab.fail["create"] = [error]
    service, _ = make_service(db, gitlab)

    raised = refuse(service, world, category)

    assert raised.retryable is retryable and raised.stage == "create"
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.REVIEW_PASSED
    assert mr_artefacts(db, world.workflow_id) == []
    assert gitlab.calls.count("create") == 1  # no blind retry here: the client retried already
    (failure,) = events(db, world.workflow_id, AuditEventType.FAILURE, "mr_creation_failed")
    assert failure.event_metadata["category"] == category.value
    assert failure.event_metadata["retryable"] is retryable
    # the earlier valid checkpoints stand; the failure is recorded beside them
    checkpoints = CheckpointService(db).list_for_workflow(world.workflow_id)
    assert checkpoints[-1].status is CheckpointStatus.FAILED
    assert CheckpointService(db).get_latest_valid(world.workflow_id).status is (
        CheckpointStatus.VALID
    )


def test_a_failure_while_checking_the_branch_is_categorised_too(db):
    world = review_world(db)
    gitlab = MockGitLab()
    gitlab.fail["compare"] = [AuthenticationFailedError("401")]
    service, _ = make_service(db, gitlab)

    error = refuse(service, world, C.GITLAB_AUTH_FAILURE)

    assert error.stage == "gate"
    assert_untouched(db, world, gitlab)


def test_a_retryable_failure_can_simply_be_run_again(db):
    world = review_world(db)
    gitlab = MockGitLab()
    gitlab.fail["create"] = [NetworkError("down")]
    service, _ = make_service(db, gitlab)

    failed = service.run(world.workflow_id)

    assert failed.outcome is MrOutcome.FAILED and failed.retryable
    assert failed.error_category == "NETWORK_ERROR"
    assert failed.to_state is WorkflowState.REVIEW_PASSED
    again = service.run(world.workflow_id)
    assert again.outcome is MrOutcome.CREATED
    assert again.to_state is WorkflowState.AWAITING_HUMAN_REVIEW
    assert len(mr_artefacts(db, world.workflow_id)) == 1


def test_error_text_never_carries_a_secret(db):
    world = review_world(db)
    gitlab = MockGitLab()
    gitlab.fail["create"] = [
        NetworkError("could not reach https://oauth2:glpat-SECRET123456789@host/x")
    ]
    service, _ = make_service(db, gitlab)

    error = refuse(service, world, C.NETWORK_ERROR)

    assert "SECRET123456789" not in error.message
    audit = AuditService(db).list_for_workflow(world.workflow_id)
    assert all("SECRET123456789" not in str(e.event_metadata) for e in audit)


# ----- the preferred target: dev if the repository has it, else the engineering base ------


def gate_passed(db, workflow_id):
    (event,) = events(db, workflow_id, AuditEventType.MR_CREATION, "mr_gate_passed")
    return event.event_metadata


def test_the_mr_goes_to_dev_when_the_repository_has_a_dev_branch(db):
    world = review_world(db)
    gitlab = MockGitLab()
    gitlab.branches["dev"] = "d" * 40
    service, _ = make_service(db, gitlab, policy=dev_preferred(db))

    result = service.create(world.workflow_id)

    assert gitlab.create_calls[0]["target_branch"] == "dev"
    (artefact,) = mr_artefacts(db, world.workflow_id)
    assert artefact.content["target_branch"] == "dev"
    assert artefact.content["target_is_preferred"] is True
    meta = gate_passed(db, world.workflow_id)
    assert (meta["target_branch"], meta["engineering_base_branch"]) == ("dev", "main")
    assert meta["preferred_target_exists"] is True and meta["fell_back_to_base"] is False
    assert result.to_state is WorkflowState.AWAITING_HUMAN_REVIEW


def test_without_a_dev_branch_the_mr_goes_to_the_branch_the_work_started_from(db):
    world = review_world(db)
    gitlab = MockGitLab()  # only main exists
    service, _ = make_service(db, gitlab, policy=dev_preferred(db))

    service.create(world.workflow_id)

    assert gitlab.create_calls[0]["target_branch"] == "main"
    (artefact,) = mr_artefacts(db, world.workflow_id)
    assert artefact.content["target_is_preferred"] is False
    meta = gate_passed(db, world.workflow_id)
    assert meta["preferred_target"] == "dev" and meta["preferred_target_exists"] is False
    assert meta["fell_back_to_base"] is True


def test_the_factory_never_creates_the_dev_branch(db):
    world = review_world(db)
    gitlab = MockGitLab()
    service, _ = make_service(db, gitlab)

    service.create(world.workflow_id)

    # the step's whole GitLab surface has no way to create a branch, and none was asked for
    assert set(gitlab.calls) <= {"compare", "ref", "find", "create"}
    assert "dev" not in gitlab.branches


def test_a_dev_branch_that_is_behind_the_work_is_refused_not_silently_used(db):
    """The Reviewer judged the change against main. If dev lacks commits main has that the work is
    built on, the MR would show a different change than the one that was reviewed."""
    world = review_world(db)
    gitlab = MockGitLab(commits_ahead=2)
    gitlab.branches["dev"] = "d" * 40
    gitlab.ahead_of["dev"] = (
        5  # ahead of dev by 5, of main by 2: dev is missing 3 of main's commits
    )
    service, _ = make_service(db, gitlab, policy=dev_preferred(db))

    error = refuse(service, world, C.TARGET_BRANCH_BEHIND)

    assert error.stage == "target" and not error.retryable
    assert_untouched(db, world, gitlab)
    assert "5 commits ahead of the target but 2" in error.message


def test_a_dev_branch_ahead_of_main_is_fine_when_it_contains_what_the_work_is_built_on(db):
    world = review_world(db)
    gitlab = MockGitLab(commits_ahead=2)
    gitlab.branches["dev"] = "d" * 40  # dev has extra commits of its own, but all of main
    gitlab.ahead_of["dev"] = 2
    service, _ = make_service(db, gitlab, policy=dev_preferred(db))

    service.create(world.workflow_id)

    assert gitlab.create_calls[0]["target_branch"] == "dev"


def test_a_failure_asking_whether_dev_exists_is_not_mistaken_for_dev_being_absent(db):
    world = review_world(db)
    gitlab = MockGitLab()
    gitlab.fail["ref"] = [AuthenticationFailedError("401")]
    service, _ = make_service(db, gitlab, policy=dev_preferred(db))

    error = refuse(service, world, C.GITLAB_AUTH_FAILURE)

    assert error.stage == "target"
    assert_untouched(db, world, gitlab)  # nothing was created on main by accident


def test_without_a_preference_the_engineering_base_is_always_the_target(db):
    world = review_world(db)
    gitlab = MockGitLab()
    gitlab.branches["dev"] = "d" * 40
    service, _ = make_service(db, gitlab, policy=mutated_engine_with_targets(db, ["dev", "main"]))

    service.create(world.workflow_id)

    assert gitlab.create_calls[0]["target_branch"] == "main"
    assert "ref" not in gitlab.calls  # nobody asked about dev


def test_when_the_work_itself_was_based_on_dev_no_lookup_is_needed(db):
    world = review_world(
        db, run_content={"repository": {"name": "owner/demo", "base_branch": "dev"}}
    )
    gitlab = MockGitLab()
    service, _ = make_service(db, gitlab, repo=repository("dev"), policy=dev_preferred(db))

    service.create(world.workflow_id)

    assert gitlab.create_calls[0]["target_branch"] == "dev"
    assert "ref" not in gitlab.calls


def test_the_fallback_branch_must_be_allowed_too(db):
    world = review_world(db)
    gitlab = MockGitLab()  # no dev: falls back to main, which this policy does not allow
    service, _ = make_service(
        db, gitlab, policy=mutated_engine_with_targets(db, ["dev"], preferred="dev")
    )

    error = refuse(service, world, C.TARGET_BRANCH_NOT_ALLOWED)

    assert error.details["target_branch"] == "main"
    assert_untouched(db, world, gitlab)


def test_a_missing_config_still_fails_instead_of_picking_dev(db):
    world = review_world(db)
    gitlab = MockGitLab()
    gitlab.branches["dev"] = "d" * 40
    service, _ = make_service(db, gitlab, repo=None)

    refuse(service, world, C.TARGET_BRANCH_MISSING_CONFIG)

    assert_untouched(db, world, gitlab)
