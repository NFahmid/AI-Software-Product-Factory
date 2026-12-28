"""``run_engineering``: one engineering iteration, from an approved story to a pushed branch.

The sequence (a plain function; a LangGraph node can call it later, nothing here knows about
graphs)::

    pre-flight -> workspace -> ENGINEERING_RUNNING -> clone + feature branch -> baseline tests
    -> assemble CodingTask -> coding harness (in the sandbox) -> policy check on the result
    -> post-run tests -> commit -> push -> records -> CI_RUNNING (or FAILED)

Who may do what: this process is the only one that holds credentials. The harness and the
test commands run in disposable containers with no GitLab credential (the harness gets only
the model API key). Commit and push go through ``GitLabService`` after the change set passed
the policy checks; its policy layer refuses any branch that is not ``ai-factory/...`` and any
protected branch. The collaborator protocol deliberately has no merge-request operation: this
run never creates one, never force-pushes, never deletes a remote branch and never falls back
to another branch name.

Nothing is committed unless the harness succeeded, the change set touches no forbidden path,
and (by default) the post-run tests pass. The post-run test command is a simple pass/fail
placeholder for the validation engine that replaces it later. On success the workflow moves
to ``CI_RUNNING``, which that later stage consumes; on any failure after the run started it
moves to ``FAILED``. Failures before the run started (pre-flight) change no state.

Corrections: iteration 2 and later continue the *same* feature branch. The branch
must already exist and sit exactly at the previous iteration's pushed commit (anything else is a
``GIT_CONFLICT``: someone moved it, and a correction on top of unknown code is refused). The clone
checks that branch out, the baseline tests are recorded but may fail (the code under correction is
known to be wrong), the commit goes on top and is pushed as a plain fast-forward: this module has
no force-push, no rebase, no reset of the remote and no way to name another branch. Each correction
is its own ``ENGINEERING_RUN`` artefact (one lineage per iteration) whose parents include the
review that asked for it. How many engineering runs a workflow may have is a rule of the
state machine, not of this module (``gtaf_factory.orchestrator.state_machine.intervention``):
``CHANGES_REQUIRED -> ENGINEERING_RUNNING`` (``_begin``) is refused once the limit is reached.
``_preflight`` checks the same rule first, so a run that would be refused is refused before it
touches anything. This module never writes ``Workflow.iteration_count``: the state machine adds
one when CI or a review sends the workflow back to ``CHANGES_REQUIRED``.

Failure handling: every failure is classified once (``gtaf_factory.agents.engineer.failures``);
the transient steps (pre-flight lookups, clone, the sandbox test runs, the harness, the push) run
under the retry policy (``gtaf_factory.agents.engineer.retry``); a terminal failure is recorded by one
defensive routine (``failure_handler.handle_failure``) that never raises. Retries are not
correction iterations and never touch ``iteration_count``.
"""

from __future__ import annotations

import shlex
import time
import uuid
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import select

from gtaf_factory.agents.engineer.agent import EngineeringAgent
from gtaf_factory.agents.engineer.context import ContextTooLargeError, FeedbackSelectionError
from gtaf_factory.agents.engineer.failure_report import format_traceback
from gtaf_factory.agents.engineer.failures import (
    EngineeringFailure,
    RecommendedAction,
    check_result_consistency,
)
from gtaf_factory.agents.engineer.models import CodingResult, CodingStatus
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.database.models.checkpoint import CheckpointStatus
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.engineering.controlled_change import parse_pytest_counts
from gtaf_factory.engineering.diff_secret_scan import scan_added_lines
from gtaf_factory.engineering.risky_changes import classify as classify_risky_changes
from gtaf_factory.engineering.secret_scan import scan_object
from gtaf_factory.engineering.workspace_digest import (
    JUNK_EXCLUDES,
    changed_paths,
    digest_workspace,
    stack_excludes,
    write_local_excludes,
)
from gtaf_factory.engineering.workspace_patch import committed_patch, workspace_patch
from gtaf_factory.engineering.workspace_reset import reset_workspace
from gtaf_factory.factory_common.logging_setup import in_stage
from gtaf_factory.factory_common.progress import reported_step
from gtaf_factory.factory_common.redaction import default_redactor, get_logger
from gtaf_factory.integrations.gitlab.branch_policy import build_branch_name, workflow_branch_name
from gtaf_factory.integrations.gitlab.errors import GitLabIntegrationError, RepositoryNotFoundError
from gtaf_factory.orchestrator.agent_executions.service import AgentExecutionService
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.ci.gate_guard import current_engineering_run
from gtaf_factory.orchestrator.costs import cap as cost_cap
from gtaf_factory.orchestrator.engineer.assembler import EngineeringContextAssembler
from gtaf_factory.orchestrator.engineer.attachment_guard import copied_attachments
from gtaf_factory.orchestrator.engineer.commit_summary import commit_summary
from gtaf_factory.orchestrator.engineer.exceptions import EngineerContextError
from gtaf_factory.orchestrator.engineer.failure_handler import handle_failure
from gtaf_factory.orchestrator.engineer.ledger import read_ledger
from gtaf_factory.orchestrator.engineer.run_context import (
    ACTOR_ID,
    AGENT_TYPE,
    ORPHAN_LABEL,
    OUTPUT_TAIL_CHARS,
    SANDBOX_ENV,
    DockerCliLike,
    EngineeringDeps,
    GitLabLike,
    RunContext,
    RunFailure,
    RunnerLike,
    new_run_id,
    stamp_checkpoint,
)
from gtaf_factory.orchestrator.engineer.run_models import (
    CommandStep,
    EngineeringRunOptions,
    EngineeringRunResult,
    FileChangeSummary,
    PolicyCheckSummary,
    TestRunSummary,
)
from gtaf_factory.orchestrator.engineer.run_records import cap, write_run_artefacts
from gtaf_factory.orchestrator.repo_profile.context import pinned_context
from gtaf_factory.orchestrator.state_machine import WorkflowStateMachine, make_audit_listener
from gtaf_factory.orchestrator.state_machine.intervention import (
    allowed_iterations,
    iteration_limit_reached,
)
from gtaf_factory.orchestrator.ui_check.service import install_self_check, vocab_for_workflow
from gtaf_factory.orchestrator.workflows.mr_revision import adopted_head_sha
from gtaf_factory.policy_engine import PolicyViolationError as EnginePolicyViolation
from gtaf_factory.sandbox import (
    NetworkMode,
    SandboxError,
    SandboxSpec,
    SandboxStatus,
    check_workspace,
    snapshot_workspace,
)
from gtaf_factory.stacks.adapters.test_reports import parse_test_counts
from gtaf_factory.validation_engine.stacks import INSTALL_TIMEOUT_SECONDS

logger = get_logger(__name__)

__all__ = [
    "DockerCliLike",
    "EngineeringDeps",
    "GitLabLike",
    "RunFailure",
    "RunnerLike",
    "new_run_id",
    "run_engineering",
]

# Kept as the module-level names other code (and the tests) refer to.
_Ctx = RunContext


# ----- classification of what a step raised, in the run's own terms ------------------------


def _classify(exc: BaseException, phase: str) -> RunFailure:
    """The legacy ``(category, phase)`` pair the result and the run artefact record."""
    if isinstance(exc, RunFailure):
        return exc
    if isinstance(exc, EngineeringFailure):
        return RunFailure(
            exc.source_category or exc.category.value,
            phase,
            exc.message,
            rule_id=exc.rule_id,
            details=exc.diagnostics,
        )
    if isinstance(exc, EnginePolicyViolation):
        return RunFailure(
            "POLICY_VIOLATION", phase, exc.message, rule_id=exc.rule_id, details=exc.details
        )
    if isinstance(exc, GitLabIntegrationError | SandboxError):
        rule = exc.details.get("rule_id") if isinstance(exc.details, dict) else None
        return RunFailure(
            exc.category.value,
            phase,
            exc.message,
            rule_id=str(rule) if rule else None,
            details=exc.details,
        )
    if isinstance(exc, EngineerContextError | ContextTooLargeError | FeedbackSelectionError):
        return RunFailure("INVALID_INPUT", phase, str(exc))
    if isinstance(exc, KeyboardInterrupt | SystemExit):
        return RunFailure("INTERRUPTED", phase, "the run was interrupted")
    return RunFailure("INTERNAL_ERROR", phase, f"unexpected {type(exc).__name__}")


def _capture_failure(
    ctx: RunContext, exc: BaseException, *, evidence: bool = True
) -> BaseException | None:
    """Classify ``exc``, set the legacy and the full failure, keep the evidence.

    Runs *inside* the workspace's lifetime so the work in progress can still be read; never
    raises. Returns ``exc`` when it is an interrupt that must be re-raised after recording.
    """
    try:
        phase = ctx.phase
        ctx.failure = _classify(exc, phase)
        if isinstance(exc, RunFailure):
            ctx.info = ctx.classify(exc, exc.phase)
        else:
            ctx.info = ctx.classify(exc, phase)
        # A unit of work can cover several phases (clone + branch, harness + policy check):
        # the phase the run was in is where the failure happened.
        ctx.info.step = phase if not isinstance(exc, RunFailure) else exc.phase
        r = ctx.result
        r.failed_phase = ctx.failure.phase
        r.error_category = ctx.failure.category
        r.error_rule_id = ctx.failure.rule_id
        r.error_message = ctx.clean(str(ctx.failure))
        r.error_details = ctx.clean_obj(ctx.failure.details)
        ctx.traceback_text = format_traceback(exc, ctx.clean)
        r.error_traceback = ctx.traceback_text
    except Exception:  # noqa: BLE001 - classification itself must not break recording
        ctx.failure = RunFailure("INTERNAL_ERROR", ctx.phase, "the failure could not be classified")
        ctx.info = ctx.classify(RuntimeError("unclassifiable"), ctx.phase)
    if evidence:
        _capture_evidence(ctx)
    return exc if isinstance(exc, KeyboardInterrupt | SystemExit) else None


def _capture_evidence(ctx: RunContext) -> None:
    """Keep what the failed attempt produced, while the workspace still exists. Never raises."""
    try:
        if ctx.workspace is None or not ctx.started or not ctx.head_before:
            return
        if not ctx.repo.exists():
            return
        if not ctx.patch:
            patch, truncated = workspace_patch(
                ctx.repo, max_bytes=ctx.options.max_patch_bytes, base=ctx.head_before
            )
            patch = ctx.clean(patch)
            if not patch.strip() and ctx.attempt_patch:
                # The workspace was reset after the failed attempt: its work is only in the copy
                # taken just before the reset.
                patch, truncated = ctx.attempt_patch, ctx.attempt_patch_truncated
            ctx.patch, ctx.patch_truncated = patch, truncated
            ctx.result.patch_preserved = bool(patch.strip())
        if ctx.digest_before and not ctx.result.changed_files:
            ctx.result.changed_files = ctx.attempt_changed or sorted(
                changed_paths(ctx.digest_before, digest_workspace(ctx.repo))
            )
    except Exception as exc:  # noqa: BLE001 - evidence is best effort
        ctx.handler_errors.append(f"evidence: {type(exc).__name__}")


def _keep_patch(ctx: RunContext) -> None:
    """Store a successful run's change with its logs, so a past version can be rebuilt after its
    branch (or the whole remote) is gone. Kept apart from ``patch``, which readers take to mean
    "nothing was pushed, this is all there is". Never raises: the pushed commit is the result."""
    commit = ctx.result.commit_sha
    if not commit or not ctx.head_before:
        return
    try:
        patch, ctx.committed_patch_truncated = committed_patch(
            ctx.repo, base=ctx.head_before, commit=commit, max_bytes=ctx.options.max_patch_bytes
        )
        ctx.committed_patch = ctx.clean(patch)
    except Exception as exc:  # noqa: BLE001 - a copy for later must not fail the run
        ctx.handler_errors.append(f"patch copy: {type(exc).__name__}")


# ----- the run -----------------------------------------------------------------------------


@in_stage("engineering")
def run_engineering(
    workflow_id: uuid.UUID,
    iteration: int = 1,
    *,
    deps: EngineeringDeps,
    options: EngineeringRunOptions | None = None,
) -> EngineeringRunResult:
    """Run one engineering iteration for ``workflow_id`` and return what happened.

    Expected failures are values (``result.status == "FAILED"`` with category and phase), not
    exceptions, and a failure always ends with the workflow in ``FAILED`` (or unchanged when
    pre-flight refused). ``KeyboardInterrupt`` is recorded and then re-raised.
    """
    if iteration < 1:
        raise ValueError("iteration must be >= 1")
    options = options or EngineeringRunOptions()
    ctx = RunContext(deps, options, workflow_id, iteration, run_id=options.run_id or new_run_id())
    interrupt: BaseException | None = None
    try:
        try:
            _preflight(ctx)
            _sweep_orphans(ctx, "start")
            _sweep_workspaces(ctx)
            workspace = _create_workspace(ctx)
            try:
                ctx.workspace = workspace
                _begin(ctx)
                _clone_and_branch(ctx)
                _setup(ctx)
                _install_ui_check(ctx)
                _baseline(ctx)
                _assemble(ctx)
                _code(ctx)
                _post_run_tests(ctx)
                _commit_and_push(ctx)
                if ctx.deferred_failure is not None:
                    raise ctx.deferred_failure
                _keep_patch(ctx)
            except BaseException as exc:  # noqa: BLE001 - recorded; interrupts re-raised below
                interrupt = _capture_failure(ctx, exc) or interrupt
            finally:
                _cleanup_workspace(ctx)
        except BaseException as exc:  # noqa: BLE001 - pre-flight and workspace creation
            interrupt = _capture_failure(ctx, exc, evidence=False) or interrupt
        finally:
            _sweep_orphans(ctx, "end")
            _verify_cleanup(ctx)
        _finish(ctx)
    finally:
        ctx.result.finished_at = deps.clock()
        ctx.result.duration_seconds = round(time.monotonic() - ctx.monotonic_start, 3)
    if interrupt is not None:
        raise interrupt
    return ctx.result


# ----- 1: pre-flight -----------------------------------------------------------------------


def _preflight(ctx: RunContext) -> None:
    ctx.phase = "preflight"
    d = ctx.deps
    workflow = d.db.get(Workflow, ctx.workflow_id)
    if workflow is None:
        raise RunFailure("INVALID_INPUT", "preflight", "the workflow was not found")
    ctx.workflow = workflow
    ctx.result.initial_state = workflow.current_state.value
    ctx.last_valid_state = workflow.current_state.value

    expected = (
        WorkflowState.READY_FOR_IMPLEMENTATION
        if ctx.iteration == 1
        else WorkflowState.CHANGES_REQUIRED
    )
    if workflow.current_state is not expected:
        raise RunFailure(
            "INVALID_INPUT",
            "preflight",
            f"iteration {ctx.iteration} needs a workflow in {expected.value}, "
            f"not {workflow.current_state.value}",
            rule_id="engineering.wrong_state",
        )
    _load_earlier_runs(ctx)

    allowed = {a.strip().casefold() for a in d.allowed_projects if a.strip()}
    if not allowed:
        raise RunFailure(
            "POLICY_VIOLATION",
            "preflight",
            "ENGINEERING_ALLOWED_PROJECTS is empty; refusing to run against any repository",
            rule_id="engineering.allowlist_empty",
        )
    not_listed = RunFailure(
        "POLICY_VIOLATION",
        "preflight",
        "the target repository is not on the engineering allowlist",
        rule_id="engineering.project_not_allowlisted",
        details={"project": d.repository.name},
    )
    if d.repository.name.strip().casefold() not in allowed:
        raise not_listed
    verification = ctx.retrying("preflight", lambda: d.gitlab.verify_repository(ctx.wf))
    resolved = [verification.path_with_namespace, str(verification.project_id)]
    if not any(name.strip().casefold() in allowed for name in resolved):
        raise not_listed
    if verification.base_branch != d.repository.base_branch:
        raise RunFailure(
            "INVALID_INPUT",
            "preflight",
            f"the configured base branch '{d.repository.base_branch}' is not the repository's "
            f"'{verification.base_branch}'",
            rule_id="engineering.base_branch_mismatch",
        )
    ctx.base_branch = verification.base_branch

    if d.docker_cli is not None:
        cli = d.docker_cli
        ctx.retrying("preflight", lambda: cli.run(["info"]))  # DOCKER_UNAVAILABLE: daemon down
        image = d.sandbox_image or d.runner.policy.image
        if cli.inspect_image(image) is None:
            raise RunFailure(
                "IMAGE_NOT_FOUND", "preflight", f"the sandbox image {image} is not available"
            )

    assembler = _assembler(ctx)
    ctx.story, ctx.design = assembler.preflight(ctx.workflow_id)
    ctx.story_id = str(ctx.story.content["story_id"])
    ctx.story_title = str(ctx.story.content["title"])
    ctx.branch = build_branch_name(ctx.story_id, ctx.story_title, d.policy, workflow_id=ctx.wf)
    own_branch = workflow_branch_name(ctx.branch, ctx.wf, d.policy)
    if ctx.iteration > 1 and _previous_branch(ctx) == own_branch:
        ctx.branch = own_branch

    def remote_sha() -> str | None:
        try:
            return d.gitlab.get_remote_ref_sha(ctx.wf, ctx.branch)
        except RepositoryNotFoundError:
            return None

    existing = ctx.retrying("preflight", remote_sha)
    if ctx.iteration == 1:
        if existing and _made_by_this_workflow(ctx, ctx.branch):
            # An earlier run of this very workflow pushed it and was cut short: a first iteration
            # never adopts or overwrites a branch, so a person decides what becomes of it.
            raise RunFailure(
                "BRANCH_ALREADY_EXISTS",
                "preflight",
                f"the branch '{ctx.branch}' already exists on the remote",
                rule_id="engineering.branch_exists",
            )
        if existing:
            # Someone else's work (an earlier merge request with the same story number and title):
            # never touched. This workflow goes on a branch of its own instead.
            ctx.branch = own_branch
            if ctx.retrying("preflight", remote_sha):
                raise RunFailure(
                    "BRANCH_ALREADY_EXISTS",
                    "preflight",
                    f"the branch '{ctx.branch}' already exists on the remote",
                    rule_id="engineering.branch_exists",
                )
    else:
        _check_iteration_limit(ctx)
        _check_correction_branch(ctx, existing)
    ctx.result.base_sha_before = ctx.retrying(
        "preflight", lambda: d.gitlab.get_remote_ref_sha(ctx.wf, ctx.base_branch)
    )

    ctx.result.story_id = ctx.story_id
    ctx.result.branch = ctx.branch
    ctx.result.base_branch = ctx.base_branch
    ctx.result.story_artefact_id = str(ctx.story.artefact_id)
    ctx.result.design_artefact_id = str(ctx.design.artefact_id)


def _made_by_this_workflow(ctx: RunContext, branch: str) -> bool:
    """Did an earlier run of this workflow create ``branch`` (its audit trail says so)?"""
    events = AuditService(ctx.deps.db).list_for_workflow(ctx.workflow_id)
    return any(
        e.event_type is AuditEventType.BRANCH_CREATED
        and (e.event_metadata or {}).get("branch") == branch
        for e in events
    )


def _previous_branch(ctx: RunContext) -> object:
    """The branch the previous iteration recorded (a correction stays on it)."""
    previous = current_engineering_run(
        ArtefactService(ctx.deps.db), ctx.workflow_id, ctx.iteration - 1
    )
    return previous.content.get("branch") if previous is not None else None


def _check_iteration_limit(ctx: RunContext) -> None:
    """Refuse a correction the state machine would refuse, before anything is touched.

    The same rule, read from the same policy (``ctx.deps.policy``): a workflow whose engineering
    runs are used up (``iteration_count`` has reached the policy's limit plus the iterations a
    human granted) may not start another, however it got into ``CHANGES_REQUIRED`` (a resume of a
    failed run included). Nothing changes: the engineering step escalates it.
    """
    assert ctx.workflow is not None
    if iteration_limit_reached(ctx.workflow, _base_limit(ctx)):
        raise RunFailure(
            "POLICY_VIOLATION",
            "preflight",
            f"iteration {ctx.iteration} is beyond the workflow's limit of "
            f"{allowed_iterations(ctx.workflow, _base_limit(ctx))} engineering runs "
            f"(iteration_count {ctx.workflow.iteration_count})",
            rule_id="engineering.iteration_limit",
        )


def _base_limit(ctx: RunContext) -> int:
    return ctx.deps.policy.review_loop().max_engineering_iterations


def _check_correction_branch(ctx: RunContext, remote_head: str | None) -> None:
    """A correction continues the previous iteration's branch, and only if it is untouched.

    The previous iteration's run must have pushed a commit; the remote branch must be at exactly
    that commit. Otherwise the correction would be built on code nobody reviewed.
    """
    previous = current_engineering_run(
        ArtefactService(ctx.deps.db), ctx.workflow_id, ctx.iteration - 1
    )
    content = previous.content if previous is not None else {}
    commit = content.get("commit_sha")
    if previous is None or not content.get("pushed") or not isinstance(commit, str) or not commit:
        raise RunFailure(
            "INVALID_INPUT",
            "preflight",
            f"iteration {ctx.iteration} needs the pushed engineering run of iteration "
            f"{ctx.iteration - 1}, and there is none",
            rule_id="engineering.no_previous_run",
        )
    if content.get("branch") != ctx.branch:
        raise RunFailure(
            "POLICY_VIOLATION",
            "preflight",
            "the previous iteration worked on another branch than the one planned now",
            rule_id="engineering.branch_changed",
            details={"previous": content.get("branch"), "planned": ctx.branch},
        )
    if remote_head is None:
        raise RunFailure(
            "INVALID_INPUT",
            "preflight",
            f"the branch '{ctx.branch}' of the previous iteration no longer exists on the remote",
            rule_id="engineering.branch_missing",
        )
    if remote_head != commit:
        # Commits people pushed on top are built on only when a person approved exactly this
        # head (``MR_EXTERNAL_COMMIT_ADOPTED``); a rewritten branch is never adopted.
        if remote_head != adopted_head_sha(ctx.deps.db, ctx.workflow_id):
            raise RunFailure(
                "GIT_CONFLICT",
                "preflight",
                f"the branch '{ctx.branch}' is at {remote_head[:12]}, not at the previous "
                f"iteration's commit {commit[:12]}: it moved, so a correction on top is refused",
                rule_id="engineering.branch_moved",
            )
        commit = remote_head
    ctx.prior_commit = commit


def _load_earlier_runs(ctx: RunContext) -> None:
    """A run after a failed one of the same iteration is a *resume*: it becomes the next version
    of that run's artefact and only gets the retry budget the earlier runs left over."""
    artefacts = ArtefactService(ctx.deps.db)
    lineages = {
        a.artefact_id
        for a in artefacts.get_for_workflow(ctx.workflow_id)
        if a.type == ArtefactType.ENGINEERING_RUN
    }
    spent = 0
    latest = None
    versions = 0
    for lineage in lineages:
        history = artefacts.get_history(lineage)
        last = history[-1]
        if last.content.get("iteration") != ctx.iteration:
            continue
        versions += len(history)
        for version in history:
            spent += int((version.content.get("retries") or {}).get("total") or 0)
        if last.content.get("status") == "FAILED" and (
            latest is None or last.created_at > latest.created_at
        ):
            latest = last
    ctx.previous_run = latest
    ctx.resume_number = versions
    ctx.budget.limit = max(0, ctx.budget.limit - spent)


def _assembler(
    ctx: RunContext, *, feature_branch: str | None = None
) -> EngineeringContextAssembler:
    d = ctx.deps
    provider, _, model = d.model.partition("/")
    if not provider or not model:
        raise RunFailure(
            "INVALID_INPUT", ctx.phase, "the model must be given as '<provider>/<model>'"
        )
    return EngineeringContextAssembler(
        d.db,
        model=model,
        provider=provider,
        timeout_seconds=d.task_timeout_seconds,
        repo_name=d.repository.name,
        base_branch=d.repository.base_branch,
        feature_branch=feature_branch,
        validation_commands=(
            list(d.repository.validation_commands) or [shlex.join(d.repository.test_command)]
        ),
        **dict(d.context_options),
    )


def _create_workspace(ctx: RunContext) -> Any:
    ctx.phase = "workspace"
    workspace = ctx.deps.workspaces.create(ctx.wf, ctx.run_id, keep=ctx.options.keep_workspace)
    ctx.workspace = workspace
    ctx.audit(AuditEventType.TOOL_INVOCATION, "workspace_created", workspace=workspace.path.name)
    return workspace


def _begin(ctx: RunContext) -> None:
    """The run is real from here: a VALID checkpoint records where a resume restarts, then the
    workflow moves to ENGINEERING_RUNNING."""
    assert ctx.workflow is not None and ctx.story is not None and ctx.design is not None
    state = ctx.workflow.current_state
    ctx.last_valid_state = state.value
    checkpoint = CheckpointService(ctx.deps.db).create(
        ctx.workflow_id,
        state=state,
        status=CheckpointStatus.VALID,
        artefact_refs=[ctx.story.id, ctx.design.id],
        iteration_count=ctx.workflow.iteration_count,
        orchestrator_context={
            "step": "engineering",
            "run_id": ctx.run_id,
            "iteration": ctx.iteration,
            "resume_number": ctx.resume_number,
            "resumable": True,
        },
    )
    stamp_checkpoint(ctx.deps.db, checkpoint)
    # For a correction this transition is where the state machine enforces the iteration limit.
    machine = WorkflowStateMachine(
        [make_audit_listener(ctx.deps.db, actor_id=ACTOR_ID)],
        max_engineering_iterations=_base_limit(ctx),
    )
    machine.transition(ctx.deps.db, ctx.workflow, WorkflowState.ENGINEERING_RUNNING)
    ctx.started = True
    ctx.commit_db()


# ----- 2: clone, branch --------------------------------------------------------------------


def _assert_git_config_clean(ctx: RunContext) -> None:
    text = (ctx.repo / ".git" / "config").read_text(encoding="utf-8", errors="replace")
    if default_redactor.redact(text) != text or scan_object(text, known=ctx.deps.known_secrets):
        raise RunFailure("POLICY_VIOLATION", ctx.phase, ".git/config contains credential material")


def _step(ctx: RunContext, text: str) -> Any:
    """Report one step of this run to whoever watches (a no-op when nobody does)."""
    return reported_step(getattr(ctx.deps, "progress", None), "engineering", text)


def _clone_and_branch(ctx: RunContext) -> None:
    verb = "Checking out" if ctx.iteration > 1 else "Creating"
    what = f"Cloning the repository. {verb} the branch {ctx.branch}"
    with _step(ctx, what) as step:
        ctx.retrying("clone", lambda: _clone_attempt(ctx), reset=lambda failure: _reset_clone(ctx))
        step.result = f"from {ctx.base_branch or 'the base branch'}"


def _reset_clone(ctx: RunContext) -> bool:
    """Each clone attempt starts from nothing: remove the partial clone, then verify."""
    import shutil

    assert ctx.workspace is not None
    shutil.rmtree(ctx.workspace.repo_path, ignore_errors=True)
    return not ctx.workspace.repo_path.exists()


def _clone_attempt(ctx: RunContext) -> None:
    d = ctx.deps
    workspace = ctx.workspace
    assert workspace is not None
    ctx.phase = "clone"
    clone = d.gitlab.clone_repository(workspace)
    d.gitlab.checkout_base_branch(workspace)
    ctx.phase = "branch"
    correction = ctx.iteration > 1
    branch = d.gitlab.create_feature_branch(
        workspace,
        ctx.story_id,
        ctx.story_title,
        "reuse" if correction else "fail",
        branch_name=ctx.branch,
    )
    if branch.name != ctx.branch:
        raise RunFailure(
            "POLICY_VIOLATION", "branch", "the created branch is not the planned branch"
        )
    if correction and (not branch.existed_remotely or branch.head_sha != ctx.prior_commit):
        raise RunFailure(
            "GIT_CONFLICT",
            "branch",
            "the checked-out branch is not at the previous iteration's pushed commit",
            rule_id="engineering.branch_moved",
            details={"expected": ctx.prior_commit, "head": branch.head_sha},
        )
    write_local_excludes(ctx.repo, JUNK_EXCLUDES + stack_excludes(ctx.repo))
    _assert_git_config_clean(ctx)
    ctx.head_before = d.gitlab.get_diff(workspace, max_bytes=1024).head_sha
    ctx.git_head_text = (ctx.repo / ".git" / "HEAD").read_text(encoding="utf-8").strip()
    ctx.audit(
        AuditEventType.BRANCH_CREATED,
        "branch_reused" if correction else "branch_created",
        iteration=ctx.iteration,
        branch=branch.name,
        base_branch=branch.base_branch,
        base_commit=clone.base_commit_sha,
        head=branch.head_sha,
    )
    ctx.commit_db()


# ----- 3: tests in the sandbox -------------------------------------------------------------


def _test_steps(ctx: RunContext) -> list[CommandStep]:
    """The test checks the baseline and post-run tests execute: every required test check of the
    validation config (each in its folder), else the configured test command at the root."""
    repository = ctx.deps.repository
    if getattr(repository, "test_steps", None):
        return list(repository.test_steps)
    return [CommandStep(name="test", command=list(repository.test_command))]


def _run_tests(ctx: RunContext, phase: Literal["baseline", "post_run"]) -> TestRunSummary:
    """Run every test check; the summary is passed only when all of them pass. A repository with
    a ``backend/`` and a ``frontend/`` has a test check for each, and both must be green."""
    d = ctx.deps
    steps = _test_steps(ctx)
    several = len(steps) > 1
    step_name = "baseline" if phase == "baseline" else "post_run_tests"
    outputs: list[str] = []
    counts: list[tuple[int | None, int | None, int | None]] = []
    duration = 0.0
    failed: tuple[CommandStep, Any] | None = None
    last: Any = None
    for index, test in enumerate(steps, start=1):
        suffix = f"-{index}" if several else ""
        spec = SandboxSpec(
            workflow_id=ctx.wf,
            run_id=f"{ctx.run_id}-{phase.replace('_', '-')}{suffix}",
            workspace_path=ctx.repo,
            command=list(test.command),
            image=d.sandbox_image,
            env={**SANDBOX_ENV, **test.env},
            network_mode=NetworkMode.NONE,
            git_read_only=True,
            workdir=test.workdir,
            timeout_seconds=test.timeout_seconds,
        )

        def attempt(spec: SandboxSpec = spec) -> Any:
            return d.runner.run(spec, context="validation")

        label = (
            "Baseline tests (before the agent changes anything)"
            if phase == "baseline"
            else "Tests after the change"
        )
        where = f" in {test.working_directory}" if test.working_directory else ""
        with _step(ctx, f"{label}: {test.shown}{where}") as reported:
            result = ctx.retrying(
                step_name, attempt, reset=lambda failure: _sweep_orphans(ctx, "retry")
            )
            last = result
            output = ctx.clean(result.stdout + "\n" + result.stderr)
            outputs.append(f"== {test.name}: {test.shown} ==\n{output}" if several else output)
            # Any common runner's summary (pytest, flutter/dart, jest, vitest, node, go).
            passed, failed_n, errors = parse_test_counts(output)
            if passed is None and failed_n is None:
                passed, failed_n, errors = parse_pytest_counts(output)
            counts.append((passed, failed_n, errors))
            duration += result.duration_seconds
            ok = result.status is SandboxStatus.COMPLETED and result.exit_code == 0
            reported.ok = ok
            reported.result = _test_outcome(ok, passed, failed_n, errors, result.exit_code)
        if not ok and failed is None:
            failed = (test, result)

    output = "\n".join(outputs)
    ctx.logs[phase] = cap(output, ctx.options.max_log_chars)
    shown_step, shown_result = failed if failed is not None else (steps[0], last)
    summary = TestRunSummary(
        phase=phase,
        command=list(shown_step.command),
        status=shown_result.status.value,
        exit_code=shown_result.exit_code,
        passed=failed is None,
        tests_passed=_sum(c[0] for c in counts),
        tests_failed=_sum(c[1] for c in counts),
        tests_errors=_sum(c[2] for c in counts),
        duration_seconds=round(duration, 3),
        container_id=shown_result.container_id,
        container_removed=shown_result.container_removed,
        network_mode=shown_result.network_mode.value,
        output_tail=(_failed_output(outputs, steps, failed) or output)[-OUTPUT_TAIL_CHARS:],
        commands=[s.shown for s in steps] if several or steps[0].workdir else [],
        failed_check=failed[0].name if failed is not None and d.repository.test_steps else None,
        failed_directory=failed[0].working_directory if failed is not None else None,
    )
    ctx.audit(
        AuditEventType.TEST_EXECUTED,
        f"{phase}_tests",
        passed=summary.passed,
        exit_code=summary.exit_code,
        status=summary.status,
        tests_passed=summary.tests_passed,
        tests_failed=summary.tests_failed,
        duration_seconds=summary.duration_seconds,
        command=summary.command,
        commands=summary.commands,
        failed_check=summary.failed_check,
    )
    return summary


def _test_outcome(
    ok: bool, passed: int | None, failed: int | None, errors: int | None, exit_code: int | None
) -> str:
    """``12 passed`` / ``3 failed, 12 passed`` / ``failed (exit code 1)``: a test run in words."""
    named = ((failed, "failed"), (errors, "errors"), (passed, "passed"))
    parts = [f"{n} {word}" for n, word in named if n]
    if parts:
        return ", ".join(parts)
    return "passed" if ok else f"failed (exit code {exit_code})"


def _sum(values: Any) -> int | None:
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def _failed_output(
    outputs: list[str], steps: list[CommandStep], failed: tuple[CommandStep, Any] | None
) -> str | None:
    """The output of the check that failed (the one a person must read), if one failed."""
    if failed is None:
        return None
    return outputs[steps.index(failed[0])]


_NODE_TOOLS = frozenset({"npm", "npx", "yarn", "pnpm"})
_EXIT_HINTS = {
    126: "the command was found but cannot be run",
    127: "the command was not found in the sandbox image",
    137: "the process was killed (out of memory, or stopped)",
    139: "the process crashed (segmentation fault)",
}


def _test_failure_detail(ctx: RunContext, summary: TestRunSummary) -> str:
    """Which command failed, where it comes from, why, and the last lines it printed: what a person
    needs to fix a failing baseline or post-run test run without opening the logs."""
    command = " ".join(summary.command)
    if summary.failed_directory and summary.failed_directory != ".":
        command = f"cd {summary.failed_directory} && {command}"
    reason = _EXIT_HINTS.get(summary.exit_code) if summary.exit_code is not None else None
    if summary.status not in ("COMPLETED", "FAILED"):  # FAILED: it ran and exited non-zero
        reason = f"the sandbox ended it with status {summary.status}"
    lines = [ln.strip() for ln in summary.output_tail.splitlines() if ln.strip()]
    tail = " | ".join(ln[:160] for ln in lines[-3:])
    source = (
        f"the '{summary.failed_check}' check of the validation config"
        if summary.failed_check
        else ctx.deps.repository.test_source
    )
    detail = (
        f"; the step that failed is the test run `{command}` ({source}), "
        f"exit code {summary.exit_code}"
    )
    if reason:
        detail += f": {reason}"
    if summary.exit_code == 127 and summary.command:
        tool = summary.command[0]
        image = getattr(ctx.deps, "sandbox_image", None) or _default_image(ctx)
        detail += f". `{tool}` is not in the sandbox image {image or '(the default one)'}"
        if tool in _NODE_TOOLS:
            detail += (
                "; npm projects run in the ai-factory-node-npm image, so the repository's check "
                "list should name it (a check list drafted again from a fresh repository profile "
                "does)"
            )
    if tail:
        detail += f". Last output: {tail}"
    return detail


def _default_image(ctx: RunContext) -> str | None:
    runner = getattr(ctx.deps, "runner", None)
    policy = getattr(runner, "policy", None)
    return getattr(policy, "image", None)


def _setup_steps(ctx: RunContext) -> list[CommandStep]:
    repository = ctx.deps.repository
    if getattr(repository, "setup_steps", None):
        return list(repository.setup_steps)
    return [
        CommandStep(name=f"install-{index}", command=list(argv))
        for index, argv in enumerate(repository.setup_commands, start=1)
    ]


def _setup(ctx: RunContext) -> None:
    """Fetch the repository's dependencies before anything runs offline.

    The repository's validation config lists its install checks (``network: proxy``), for example
    ``flutter pub get`` or ``npm ci`` in ``frontend/``. They run here, once each in their folder,
    with the install proxy as the only network, into the workspace or the image's package-cache
    volume; the baseline, the coding agent and CI then need no network. A repository with no
    install check skips this.
    """
    d = ctx.deps
    steps = _setup_steps(ctx)
    if not steps:
        ctx.audit(AuditEventType.TOOL_INVOCATION, "setup_skipped", iteration=ctx.iteration)
        return
    ctx.phase = "setup"
    runner = d.install_runner or d.runner
    for index, step in enumerate(steps, start=1):
        argv = list(step.command)
        spec = SandboxSpec(
            workflow_id=ctx.wf,
            run_id=f"{ctx.run_id}-setup-{index}",
            workspace_path=ctx.repo,
            command=argv,
            image=d.sandbox_image,
            env={**SANDBOX_ENV, **step.env},
            network_mode=NetworkMode.NONE if step.offline else NetworkMode.PROXY,
            timeout_seconds=step.timeout_seconds or INSTALL_TIMEOUT_SECONDS,
            git_read_only=True,
            cache_writable=not step.offline,
            workdir=step.workdir,
        )

        def attempt(spec: SandboxSpec = spec, offline: bool = step.offline) -> Any:
            return (d.runner if offline else runner).run(spec, context="validation")

        where = f" in {step.working_directory}" if step.working_directory else ""
        with _step(
            ctx,
            f"Installing dependencies: {step.shown}{where} (through the install proxy, "
            f"{index} of {len(steps)})",
        ) as shown:
            result = ctx.retrying(
                "setup", attempt, reset=lambda failure: _sweep_orphans(ctx, "retry")
            )
            ok = result.status is SandboxStatus.COMPLETED and result.exit_code == 0
            shown.ok = ok
            shown.result = "installed" if ok else f"failed (exit code {result.exit_code})"
        ctx.audit(
            AuditEventType.TOOL_INVOCATION,
            "setup_done" if ok else "setup_failed",
            iteration=ctx.iteration,
            command=argv,
            working_directory=step.working_directory,
            exit_code=result.exit_code,
            status=result.status.value,
            duration_seconds=round(result.duration_seconds, 3),
        )
        ctx.commit_db()
        if not ok and step.tolerant:
            continue  # the checks after it give the verdict (``tolerate_failure``)
        if not ok:
            output = ctx.clean((result.stderr or result.stdout).strip())
            tail = " | ".join(line.strip()[:160] for line in output.splitlines() if line.strip())
            raise RunFailure(
                "VALIDATION_FAILED",
                "setup",
                f"SETUP_FAILING: installing the dependencies failed: `{step.shown}` "
                f"(status {result.status.value}, exit code {result.exit_code})"
                + (f". Last output: {tail[-600:]}" if tail else "")
                + ". Check that the install proxy allows the package registry "
                "(PREVIEW_EGRESS_ALLOWLIST) and that the repository's lock file is current.",
                rule_id="engineering.setup_failed",
            )


def _baseline_not_needed(ctx: RunContext) -> str | None:
    """Why the baseline test run can be skipped, or None when it must run.

    The baseline answers one question: did the repository's own tests pass before the agent
    touched anything? Two cases already have the answer:

    * a correction round (iteration 2 and later) starts from code that CI or the Reviewer found
      wanting, so failing tests are expected there (the run records them and does not stop);
    * an earlier run passed the same tests at the same base commit of the same repository, so the
      answer is known (the base commit is the branch head the run started from).
    """
    if ctx.iteration > 1:
        return "a correction round starts from code already sent back; failing tests are expected"
    sha = ctx.result.base_sha_before
    if not sha:
        return None
    d = ctx.deps
    steps = _test_steps(ctx)
    argv = list(steps[0].command)
    shown = [s.shown for s in steps] if len(steps) > 1 or steps[0].workdir else []
    earlier = d.db.scalars(
        select(Artefact).where(
            Artefact.type == ArtefactType.ENGINEERING_RUN,
            Artefact.content["base_sha_before"].astext == sha,
        )
    ).all()
    for row in earlier:
        content = row.content
        baseline = content.get("baseline_tests") or {}
        repository = content.get("repository") or {}
        same = (
            baseline.get("commands") == shown
            if shown
            else (baseline.get("command") == argv and not baseline.get("commands"))
        )
        if repository.get("name") == d.repository.name and baseline.get("passed") is True and same:
            return (
                f"the repository's tests already passed at this base commit ({sha[:8]}) in "
                f"run {content.get('run_id')}"
            )
    return None


def _baseline(ctx: RunContext) -> None:
    ctx.phase = "baseline"
    skipped = _baseline_not_needed(ctx)
    if skipped is not None:
        ctx.audit(
            AuditEventType.TOOL_INVOCATION,
            "baseline_skipped",
            reason=skipped,
            iteration=ctx.iteration,
        )
        ctx.commit_db()
        return
    before = digest_workspace(ctx.repo)
    summary = _run_tests(ctx, "baseline")
    ctx.result.baseline = summary
    ctx.commit_db()
    # A correction starts from code that was found wanting (CI or the Reviewer sent it back), so
    # failing tests are expected there: they are recorded, and the feedback says what to fix.
    if not summary.passed and ctx.iteration == 1:
        raise RunFailure(
            "VALIDATION_FAILED",
            "baseline",
            "BASELINE_FAILING: the repository's own tests fail before the agent changed "
            f"anything (status {summary.status}, exit code {summary.exit_code})"
            + _test_failure_detail(ctx, summary),
            rule_id="engineering.baseline_failing",
        )
    after = digest_workspace(ctx.repo)
    touched = sorted(changed_paths(before, after))
    if touched:
        raise RunFailure(
            "VALIDATION_FAILED",
            "baseline",
            f"BASELINE_DIRTY: the baseline test run modified the workspace: {touched[:5]}",
            rule_id="engineering.baseline_dirty",
        )


# ----- 4: the task, the agent --------------------------------------------------------------


def _install_ui_check(ctx: RunContext) -> None:
    """Give the Engineer the UI consistency check to run on its own change (best effort).

    The checker and the project's measured look go into ``.git/ai-factory`` (outside the work
    tree). Without a pinned profile with UI files there is nothing to check against; a failure
    here only means the Engineer learns about violations from CI instead.
    """
    try:
        vocab = vocab_for_workflow(ctx.deps.db, ctx.workflow_id)
        if vocab is None:
            return
        installed = install_self_check(ctx.repo, vocab, ctx.deps.repository.base_branch)
        ctx.audit(
            AuditEventType.TOOL_INVOCATION,
            "ui_self_check_installed" if installed else "ui_self_check_unavailable",
            iteration=ctx.iteration,
        )
    except Exception:  # noqa: BLE001 - optional tooling must never fail the run
        logger.warning("could not install the UI self-check", exc_info=True)


def _assemble(ctx: RunContext) -> None:
    ctx.phase = "context"
    with _step(
        ctx, "Preparing what the coding agent will read: the story, the design, the repository"
    ) as step:
        assembled = _assembler(ctx, feature_branch=ctx.branch)(
            ctx.workflow_id, ctx.iteration, ctx.repo
        )
        step.result = "task written"
    ctx.assembled = assembled
    ctx.result.context_manifest_id = assembled.manifest_artefact_id
    ctx.commit_db()


def _accumulate(ctx: RunContext, coding: CodingResult) -> None:
    """Every harness attempt costs tokens, successful or not: all of it counts."""
    ctx.spent_any = True
    ctx.spent_input_tokens += coding.input_tokens or 0
    ctx.spent_output_tokens += coding.output_tokens or 0
    if coding.estimated_cost_usd is not None:
        ctx.spent_cost_reported = True
        ctx.spent_cost_usd += Decimal(str(coding.estimated_cost_usd))


def _code(ctx: RunContext) -> None:
    """The harness and the policy check on its result are one retry unit: whatever is retried
    starts again from the clean state the harness first saw."""
    d = ctx.deps
    assert ctx.assembled is not None and ctx.story is not None and ctx.design is not None
    ctx.phase = "harness"
    task = ctx.assembled.task
    inputs = [ctx.story.artefact_id, ctx.design.artefact_id]
    if ctx.assembled.manifest_artefact_id:
        inputs.append(uuid.UUID(ctx.assembled.manifest_artefact_id))
    run_metadata: dict[str, Any] = {"iteration": ctx.iteration}
    project = pinned_context(d.db, ctx.workflow_id, "engineer")
    if project is not None:
        run_metadata["repo_profile"] = project.reference()
    ctx.execution = AgentExecutionService(d.db).start(
        ctx.workflow_id,
        AGENT_TYPE,
        model=task.model,
        provider=task.provider,
        input_artefact_ids=inputs,
        run_metadata=run_metadata,
    )
    ctx.result.agent_execution_id = str(ctx.execution.execution_id)
    ctx.commit_db()

    ctx.sandbox_snapshot = snapshot_workspace(ctx.repo)
    ctx.digest_before = digest_workspace(ctx.repo)
    ctx.audit(
        AuditEventType.CODE_GENERATION,
        "harness_started",
        harness=getattr(d.harness, "name", type(d.harness).__name__),
        model=task.model,
        provider=task.provider,
        task_id=task.task_id,
        timeout_seconds=task.timeout_seconds,
    )
    with _step(
        ctx, f"The coding agent ({task.model}) is implementing the story in the sandbox"
    ) as step:
        ctx.retrying(
            "harness", lambda: _harness_attempt(ctx), reset=lambda f: _reset_for_harness(ctx)
        )
        files = len(ctx.coding.changed_files) if ctx.coding is not None else None
        step.result = None if files is None else f"{files} file{'s' if files != 1 else ''} changed"


def _harness_attempt(ctx: RunContext) -> None:
    d = ctx.deps
    assert ctx.assembled is not None
    ctx.phase = "harness"
    # The workflow's cost cap (WORKFLOW_COST_CAP_USD plus grants), with what this run spent so far:
    # no further attempt once it is reached. Not retried; a person adds money and resumes.
    try:
        cost_cap.check(d.db, ctx.workflow_id, in_flight_usd=ctx.spent_cost_usd)
    except cost_cap.CostCapReachedError as exc:
        raise RunFailure(
            cost_cap.COST_CAP_CATEGORY,
            "harness",
            str(exc),
            rule_id="workflow.cost_cap",
            details={"spent_usd": exc.status.spent_usd, "cap_usd": exc.status.cap_usd},
        ) from None
    task = ctx.assembled.task
    coding = EngineeringAgent(d.harness).implement(task, ctx.repo)
    ctx.coding = coding
    _accumulate(ctx, coding)
    ctx.logs["harness_stdout"] = cap(ctx.clean(coding.stdout), ctx.options.max_log_chars)
    ctx.logs["harness_stderr"] = cap(ctx.clean(coding.stderr), ctx.options.max_log_chars)
    result = ctx.result
    result.harness_name = coding.harness_name
    result.harness_status = coding.status.value
    result.model, result.provider = coding.model, coding.provider
    result.input_tokens = coding.input_tokens
    result.output_tokens = coding.output_tokens
    result.estimated_cost_usd = coding.estimated_cost_usd
    ctx.audit(
        AuditEventType.CODE_GENERATED,
        "harness_finished",
        status=coding.status.value,
        failure_category=coding.failure_category.value if coding.failure_category else None,
        exit_code=coding.exit_code,
        duration_seconds=round(coding.duration_seconds, 3),
        input_tokens=coding.input_tokens,
        output_tokens=coding.output_tokens,
        estimated_cost_usd=coding.estimated_cost_usd,
        changed_files=len(coding.changed_files),
    )
    ctx.commit_db()
    if coding.status is not CodingStatus.SUCCESS:
        raise ctx.classify(coding, "harness")
    _policy_check(ctx, "after_harness")
    # The git state is the source of truth for what changed: a result that contradicts itself
    # or git is an invalid result, whatever it claims.
    problem = check_result_consistency(coding, ctx.changed)
    if problem is not None:
        ctx.phase = "harness"
        raise problem


def _keep_attempt_evidence(ctx: RunContext) -> None:
    """Copy what a failed harness attempt changed before the reset wipes it. Never raises.

    Without this, a timed-out agent that edited files for ten minutes leaves a failed run with an
    empty patch, and a file list made of whatever the reset removed.
    """
    try:
        if not ctx.head_before or not ctx.repo.exists():
            return
        patch, truncated = workspace_patch(
            ctx.repo, max_bytes=ctx.options.max_patch_bytes, base=ctx.head_before
        )
        ctx.attempt_patch = ctx.clean(patch) if patch.strip() else ""
        ctx.attempt_patch_truncated = truncated
        ctx.attempt_changed = sorted(changed_paths(ctx.digest_before, digest_workspace(ctx.repo)))
    except Exception as exc:  # noqa: BLE001 - evidence is best effort
        ctx.handler_errors.append(f"attempt evidence: {type(exc).__name__}")


def _reset_for_harness(ctx: RunContext) -> bool:
    """Back to the state the first attempt saw: reset the tree, remove leftover containers, and
    verify both. ``False`` (retrying stops, a human is called) if either cannot be guaranteed."""
    _keep_attempt_evidence(ctx)  # the reset discards the failed attempt's work: copy it first
    if not ctx.head_before or not reset_workspace(ctx.repo, ctx.head_before):
        return False
    if digest_workspace(ctx.repo) != ctx.digest_before:
        return False
    return _sweep_orphans(ctx, "retry")


# ----- 5: policy check on the result -------------------------------------------------------


def _policy_check(ctx: RunContext, stage: str) -> None:
    """Inspect what the untrusted side changed, before anything is committed."""
    d = ctx.deps
    workspace = ctx.workspace
    assert workspace is not None and ctx.coding is not None
    ctx.phase = "policy_check"
    changed = changed_paths(ctx.digest_before, digest_workspace(ctx.repo))
    summary = PolicyCheckSummary(stage=stage, passed=False, changed_files=sorted(changed))

    def fail(failure: RunFailure, violations: list[str], findings: int = 0) -> RunFailure:
        ctx.result.policy_checks.append(
            summary.model_copy(
                update={"violations": violations[:20], "integrity_findings": findings}
            )
        )
        ctx.audit(
            AuditEventType.TOOL_INVOCATION,
            "policy_check",
            stage=stage,
            passed=False,
            rule_id=failure.rule_id,
            violations=violations[:20],
        )
        ctx.commit_db()
        return failure

    try:
        d.policy.check_changed_paths(
            sorted(changed | set(ctx.coding.changed_files)), workflow_id=ctx.wf
        )
    except EnginePolicyViolation as exc:
        violations = [str(v) for v in exc.details.get("violations", [])]
        raise fail(_classify(exc, "policy_check"), violations) from None

    sandbox_policy = d.runner.policy
    report = check_workspace(
        ctx.repo,
        ctx.sandbox_snapshot,
        max_total_bytes=sandbox_policy.max_workspace_bytes,
        forbidden_patterns=sandbox_policy.forbidden_file_patterns,
    )
    if not report.clean:
        findings = [f"{f.path}: {f.reason}" for f in report.findings]
        raise fail(
            RunFailure(
                "POLICY_VIOLATION",
                "policy_check",
                "the workspace failed the integrity check",
                rule_id="engineering.integrity",
                details={"findings": findings[:20]},
            ),
            findings,
            len(findings),
        )
    # Secrets inside what the run wrote (red-team G1): the model key, a GitLab token or a private
    # key pasted into an ordinary file. Never committed, and no person can wave it through.
    secrets = scan_added_lines(
        ctx.repo,
        changed,
        (p for p in changed if not (ctx.repo / p).exists()),
        known=d.known_secrets,
    )
    if secrets:
        found = sorted({str(hit) for hit in secrets})
        raise fail(
            RunFailure(
                "POLICY_VIOLATION",
                "policy_check",
                "the change contains a secret (a key, token or password); nothing was committed",
                rule_id="engineering.secret_in_change",
                details={"findings": found[:20]},
            ),
            found,
        )
    # What a person must see before CI runs on it (red-team G3/G4): deleted tests, many deleted
    # files, changed install scripts or dependencies. Recorded, not failed: the workflow waits
    # for a person after the push (``_record_success``).
    ctx.result.risky_changes = [
        item.as_dict()
        for item in classify_risky_changes(
            ctx.repo,
            changed,
            [p for p in changed if not (ctx.repo / p).exists()],
            d.policy.risky_changes(),
        )
    ]
    attached = ctx.assembled.task.attachments if ctx.assembled is not None else []
    copies = copied_attachments(ctx.repo, changed, attached)
    if copies:
        raise fail(
            RunFailure(
                "POLICY_VIOLATION",
                "policy_check",
                "the change contains a copy of a file attached to the request",
                rule_id="engineering.attachment_committed",
                details={"findings": copies[:20]},
            ),
            copies,
        )
    head_text = (ctx.repo / ".git" / "HEAD").read_text(encoding="utf-8").strip()
    head = d.gitlab.get_diff(workspace, max_bytes=1024).head_sha
    if head_text != ctx.git_head_text or head != ctx.head_before:
        raise fail(
            RunFailure(
                "POLICY_VIOLATION",
                "policy_check",
                "HEAD moved while the untrusted side ran",
                rule_id="engineering.head_moved",
            ),
            ["HEAD moved"],
        )
    try:
        _assert_git_config_clean(ctx)
    except RunFailure as exc:
        raise fail(exc, [str(exc)]) from None
    if stage == "after_harness" and not changed:
        raise fail(
            RunFailure(
                "NO_CHANGES",
                "policy_check",
                "the harness reported success but the workspace is unchanged",
            ),
            [],
        )
    ctx.changed = frozenset(changed)
    ctx.result.changed_files = sorted(changed)
    if ctx.workspace is not None:
        ctx.result.ledger = read_ledger(ctx.workspace.repo_path)
    ctx.result.policy_checks.append(summary.model_copy(update={"passed": True}))
    ctx.audit(
        AuditEventType.TOOL_INVOCATION,
        "policy_check",
        stage=stage,
        passed=True,
        changed_files=sorted(changed),
    )
    ctx.commit_db()


# ----- 6: post-run tests -------------------------------------------------------------------


def _post_run_tests(ctx: RunContext) -> None:
    """Placeholder for the validation engine: run the test command, record pass or fail."""
    ctx.phase = "post_run_tests"
    summary = _run_tests(ctx, "post_run")
    ctx.result.post_run_tests = summary
    ctx.commit_db()
    _policy_check(ctx, "after_tests")  # the test run is untrusted too
    ctx.phase = "post_run_tests"
    if summary.passed:
        return
    failure = RunFailure(
        "VALIDATION_FAILED",
        "post_run_tests",
        f"the post-run tests failed (status {summary.status}, exit code {summary.exit_code})"
        + _test_failure_detail(ctx, summary),
        rule_id="engineering.post_run_tests_failed",
    )
    if ctx.options.push_on_test_failure and ctx.options.push:
        ctx.deferred_failure = failure  # pushed for inspection, still recorded as a failure
        return
    patch, truncated = workspace_patch(ctx.repo, max_bytes=ctx.options.max_patch_bytes)
    ctx.patch, ctx.patch_truncated = ctx.clean(patch), truncated
    ctx.result.patch_preserved = True
    raise failure


# ----- 7: commit and push, in this process -------------------------------------------------


def commit_mismatch(
    *, iteration: int, truncated: bool, committed: set[str], checked: set[str], files_changed: int
) -> bool:
    """True when the commit is not the change set the policy check saw.

    The first iteration's diff against the base branch is exactly its change set. Later, the diff
    also holds the earlier iterations' files. A file this iteration put back to its base state (a
    reviewer asked to move the change elsewhere) is in the change set but has no diff against the
    base any more, so it need not be in ``committed``; the commit must still touch exactly the
    files that were checked, which the count says.
    """
    if truncated:
        return True
    if iteration == 1:
        return committed != checked
    return files_changed != len(checked)


def _commit_and_push(ctx: RunContext) -> None:
    d = ctx.deps
    workspace = ctx.workspace
    assert workspace is not None
    ctx.phase = "commit"
    # A correction's subject says what it answers ("address B1, AC2 (iteration 2)"), so the
    # branch history is not N copies of the story title.
    feedback = ctx.assembled.task.previous_review_feedback if ctx.assembled is not None else []
    summary = commit_summary(ctx.story_title, ctx.iteration, feedback)
    with _step(ctx, "Committing the change on the branch") as step:
        commit = d.gitlab.commit_changes(
            workspace, ctx.wf, ctx.story_id, summary, engineering_run_id=ctx.run_id
        )
        step.result = f"{commit.sha[:8]}, {commit.files_changed} file(s)"
    ctx.commit = commit
    ctx.result.commit_sha = commit.sha
    diff = d.gitlab.get_diff(workspace)
    ctx.diff = diff
    ctx.result.diff_files = [
        FileChangeSummary(
            path=f.path, status=f.status.value, additions=f.additions, deletions=f.deletions
        )
        for f in diff.files
    ]
    committed = {f.path for f in diff.files}
    mismatch = commit_mismatch(
        iteration=ctx.iteration,
        truncated=diff.truncated,
        committed=committed,
        checked=set(ctx.changed),
        files_changed=commit.files_changed,
    )
    if mismatch:
        raise RunFailure(
            "POLICY_VIOLATION",
            "commit",
            "the commit does not match the change set the policy check saw: "
            f"committed={sorted(committed)} checked={sorted(ctx.changed)}",
            rule_id="engineering.commit_mismatch",
        )
    ctx.audit(
        AuditEventType.TOOL_INVOCATION,
        "commit",
        commit_sha=commit.sha,
        branch=commit.branch,
        files=commit.files_changed,
        message=commit.message.splitlines()[0],
    )
    ctx.commit_db()

    ctx.phase = "push"
    if not ctx.options.push:
        ctx.audit(AuditEventType.TOOL_INVOCATION, "push_skipped", reason="dry run")
        return
    # A push is idempotent for the same commit, so a transient failure is retried as is. A
    # rejection (non-fast-forward) is a conflict: never retried, never forced, never pushed
    # under another name; the local commit and its patch are kept as evidence.
    with _step(ctx, f"Pushing the branch {ctx.branch} to GitLab") as step:
        pushed = ctx.retrying("push", lambda: d.gitlab.push_branch(workspace), reset=lambda f: True)
        step.result = f"pushed {pushed.sha[:8]}"
    ctx.phase = "push"
    if pushed.sha != commit.sha or not pushed.remote_verified:
        raise RunFailure("GIT_CONFLICT", "push", "the pushed SHA differs from the commit")
    ctx.result.pushed = True
    remote = d.gitlab.get_remote_ref_sha(ctx.wf, ctx.branch)
    ctx.result.remote_branch_sha = remote
    ctx.result.base_sha_after = d.gitlab.get_remote_ref_sha(ctx.wf, ctx.base_branch)
    ctx.audit(
        AuditEventType.TOOL_INVOCATION,
        "push",
        branch=pushed.branch,
        commit_sha=pushed.sha,
        remote_sha=remote,
        base_before=ctx.result.base_sha_before,
        base_after=ctx.result.base_sha_after,
    )
    ctx.commit_db()
    if remote != commit.sha:
        raise RunFailure("GIT_CONFLICT", "push", "the remote branch is not at the commit SHA")


# ----- 8: cleanup, records, final state ----------------------------------------------------


def _cleanup_workspace(ctx: RunContext) -> None:
    """Remove the workspace (unless kept for debugging). Never raises, never masks a failure."""
    workspace = ctx.workspace
    if workspace is None:
        return
    try:
        if workspace.keep:
            logger.warning("Keeping workspace for debugging: %s", workspace.path)
        workspace.cleanup()
    except Exception as exc:  # noqa: BLE001 - recorded; the run's own outcome stands
        ctx.handler_errors.append(f"workspace cleanup: {type(exc).__name__}")
        logger.error(
            "run %s: the workspace could not be removed: %s", ctx.run_id, type(exc).__name__
        )


def _sweep_orphans(ctx: RunContext, when: str) -> bool:
    """Remove leftover sandbox containers of this workflow (by label). ``True`` if none remain.

    Runs at the start of a run (leftovers of a crashed one), before a retry, and at the end.
    Never raises; a container that cannot be removed is reported, not hidden.
    """
    cli = ctx.deps.docker_cli
    if cli is None:
        return True
    removed: list[str] = []
    failed: list[str] = []
    try:
        rows = cli.list_labelled(f"{ORPHAN_LABEL}={ctx.wf}")
        for row in rows:
            name = row.get("Names", "").split(",")[0].strip()
            if not name:
                continue
            try:
                cli.remove(name)
                removed.append(name)
            except Exception:  # noqa: BLE001 - reported below
                failed.append(name)
    except Exception as exc:  # noqa: BLE001 - listing failed: unknown, so not claimed clean
        ctx.handler_errors.append(f"orphan sweep ({when}): {type(exc).__name__}")
        return False
    if (removed or failed) and ctx.workflow is not None:
        try:
            ctx.audit(
                AuditEventType.TOOL_INVOCATION,
                "orphan_sweep",
                when=when,
                removed=removed,
                failed=failed,
            )
        except Exception:  # noqa: BLE001 - observing the sweep must not change its outcome
            pass
    if failed:
        ctx.result.cleanup["container_cleanup_failed"] = True
    return not failed


def _sweep_workspaces(ctx: RunContext) -> None:
    """Remove the workspaces of runs of this workflow that were killed (they never clean up).

    Only one run of a workflow works at a time, so every other run directory is a leftover.
    Never raises; what was removed is audited.
    """
    try:
        removed = ctx.deps.workspaces.remove_leftovers(ctx.wf, keep_run_id=ctx.run_id)
    except Exception as exc:  # noqa: BLE001 - housekeeping must not stop the run
        ctx.handler_errors.append(f"workspace sweep: {type(exc).__name__}")
        return
    if removed:
        logger.warning(
            "run %s: removed %d leftover workspace(s): %s", ctx.run_id, len(removed), removed
        )
        try:
            ctx.audit(AuditEventType.TOOL_INVOCATION, "orphan_workspace_sweep", removed=removed)
        except Exception:  # noqa: BLE001 - observing the sweep must not change its outcome
            pass


def _verify_cleanup(ctx: RunContext) -> None:
    d = ctx.deps
    workspace = ctx.workspace
    removed: bool | None = None
    if workspace is not None:
        removed = None if ctx.options.keep_workspace else not workspace.path.exists()
    containers: bool | None = None
    if d.docker_cli is not None and ctx.started:
        try:
            rows = d.docker_cli.list_labelled(f"{ORPHAN_LABEL}={ctx.wf}")
        except Exception:  # noqa: BLE001 - verification only; a failure is reported as unknown
            rows = None  # type: ignore[assignment]
        if rows is not None:
            prefix = f"ai-factory-{ctx.wf}-{ctx.run_id}-"
            names = (row.get("Names", "").split(",")[0].strip() for row in rows)
            containers = not any(name.startswith(prefix) for name in names)
    failed_flag = ctx.result.cleanup.get("container_cleanup_failed")
    ctx.result.cleanup = {"workspace_removed": removed, "containers_removed": containers}
    if failed_flag:
        ctx.result.cleanup["container_cleanup_failed"] = True


def _finish(ctx: RunContext) -> None:
    """Record the outcome. A failure goes to ``handle_failure``; so does a success that cannot
    be recorded (the workflow must never be left in ENGINEERING_RUNNING with no record)."""
    if ctx.failure is None:
        try:
            _record_success(ctx)
            return
        except Exception as exc:  # noqa: BLE001 - becomes a recorded failure
            try:
                ctx.deps.db.rollback()
            except Exception as reset_error:  # noqa: BLE001 - the original failure is recorded below
                logger.warning(
                    "run %s: the session could not be rolled back: %s",
                    ctx.run_id,
                    type(reset_error).__name__,
                )
            ctx.failure = RunFailure(
                "INTERNAL_ERROR", "record", f"the run could not be recorded: {type(exc).__name__}"
            )
            ctx.info = ctx.classify(exc, "record")
            ctx.info.recommended_action = RecommendedAction.HUMAN_INTERVENTION
            ctx.traceback_text = format_traceback(exc, ctx.clean)
            ctx.result.error_traceback = ctx.traceback_text
    handle_failure(ctx)


def _record_success(ctx: RunContext) -> None:
    """Persist a successful run: artefacts, the agent execution, the final state."""
    d = ctx.deps
    result = ctx.result
    result.status = "SUCCEEDED"
    result.retry_count = ctx.retry_log.retries
    result.attempts = [a.as_dict() for a in ctx.retry_log.attempts]
    result.last_valid_state = ctx.last_valid_state or result.initial_state
    result.resume_number = ctx.resume_number
    if ctx.previous_run is not None:
        result.resumed_from_run_artefact_id = str(ctx.previous_run.artefact_id)
    if ctx.spent_any:
        result.total_input_tokens = ctx.spent_input_tokens
        result.total_output_tokens = ctx.spent_output_tokens
        result.total_cost_usd = float(ctx.spent_cost_usd)
    if ctx.workflow is None:
        return
    result.final_state = ctx.workflow.current_state.value
    run_artefact, logs_artefact = write_run_artefacts(ctx, "SUCCEEDED")

    if ctx.execution is not None:
        execution = ctx.execution
        execution.retry_count = ctx.retry_log.retries
        AgentExecutionService(d.db).complete(
            execution,
            output_artefact_ids=[run_artefact.artefact_id, logs_artefact.artefact_id],
            input_tokens=ctx.spent_input_tokens if ctx.spent_any else None,
            output_tokens=ctx.spent_output_tokens if ctx.spent_any else None,
            estimated_cost=ctx.spent_cost_usd if ctx.spent_cost_reported else None,
        )

    if ctx.options.push:
        machine = WorkflowStateMachine([make_audit_listener(d.db, actor_id=ACTOR_ID)])
        if result.risky_changes:
            # A person looks before CI runs on it: an install script would run in the CI install
            # check, and deleted tests would make the checks pass for the wrong reason.
            machine.transition(d.db, ctx.workflow, WorkflowState.AWAITING_CHANGE_APPROVAL)
            ctx.audit(
                AuditEventType.RISKY_CHANGE_FLAGGED,
                "risky_change_flagged",
                commit_sha=result.commit_sha,
                run_artefact_id=str(run_artefact.artefact_id),
                items=[f"{i['path']}: {i['detail']}" for i in result.risky_changes[:20]],
                total=len(result.risky_changes),
            )
        else:
            # The validation stage that follows consumes CI_RUNNING.
            machine.transition(d.db, ctx.workflow, WorkflowState.CI_RUNNING)
    # A dry run leaves the workflow in ENGINEERING_RUNNING by design (debugging only).
    result.final_state = ctx.workflow.current_state.value
    ctx.commit_db()
