"""The ``CI_RUNNING`` step: validate the engineering run's code, gate it, route the workflow.

::

    CI_RUNNING -> run_and_record_validation -> evaluate_ci_gate
        passed                  -> REVIEW_RUNNING
        blocked_correctable     -> CHANGES_REQUIRED   (Engineering gets the CI summary)
        blocked_non_correctable -> FAILED             (failure category preserved)

A plain class with no LangGraph in it (``make_run_ci_node`` in ``gtaf_factory.orchestrator.graph.nodes`` is
the thin node around it), like ``run_engineering``.

* **Inputs come from the store, not the caller.** The iteration, the parent engineering run and
  the repository (for the check config) are read from the workflow's latest ``ENGINEERING_RUN``
  artefact. The workspace comes from the injected ``WorkspaceProvider``.
* **Re-entrant.** If a CI result for this iteration (of this engineering run) already exists,
  nothing is run again: the gate is evaluated on it and the workflow is routed. If the workflow
  has already been routed, the step returns that outcome and changes nothing.
* **Fail closed.** If no result can be produced (the check config is invalid, the validation
  crashed), the gate sees a missing result and the workflow goes to ``FAILED``; the error is in
  the audit trail and in the result.
* **Host checks** (``host_checks_for``): checks run on the host on the same checkout after the
  sandbox checks, recorded in the same result. The UI consistency check
  (``gtaf_factory.orchestrator.ui_check``) is one: a change that does not look like the project fails CI and
  goes back to Engineering with each violation and its fix.
* **Every decision is audited**: the gate decision (``CI_GATE_EVALUATED``, with the CI artefact
  id and iteration) and the transition (``STATE_TRANSITIONED``, carrying the same id). On a
  move to ``FAILED`` a ``FAILED`` checkpoint records the state the workflow was in; the earlier
  ``VALID`` checkpoints are never touched, so the last valid state survives (FR-02, FR-19).
* **No loop is closed here.** Routing to ``CHANGES_REQUIRED`` is a single transition. Sending the
  workflow back through Engineering, and capping how often
  (``review_loop.max_engineering_iterations``, enforced by the state machine), belongs to the
  correction loop.
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import Callable, Iterable, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.checkpoint import CheckpointStatus
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.factory_common.logging_setup import in_stage
from gtaf_factory.factory_common.progress import ProgressSink, reported_step
from gtaf_factory.factory_common.redaction import default_redactor, get_logger
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.ci.gate_guard import (
    ci_result_for_iteration,
    current_engineering_run,
    evaluate_workflow_gate,
)
from gtaf_factory.orchestrator.state_machine.audit import make_audit_listener
from gtaf_factory.orchestrator.state_machine.machine import WorkflowStateMachine
from gtaf_factory.sandbox.policies import NetworkMode
from gtaf_factory.validation_engine.baseline import (
    BaselineCache,
    annotate_with_base,
    failed_optional,
)
from gtaf_factory.validation_engine.config import ValidationConfig
from gtaf_factory.validation_engine.gate import GateDecision, GateOutcome, GatePolicy
from gtaf_factory.validation_engine.loader import load_validation_config
from gtaf_factory.validation_engine.models import ValidationRunResult
from gtaf_factory.validation_engine.recording import HostCheck, run_and_record_validation
from gtaf_factory.validation_engine.runner import SandboxRunner, run_validation

logger = get_logger(__name__)

ACTOR_ID = "ci_step"

_TARGET_BY_OUTCOME: dict[GateOutcome, WorkflowState] = {
    GateOutcome.PASSED: WorkflowState.REVIEW_RUNNING,
    GateOutcome.BLOCKED_CORRECTABLE: WorkflowState.CHANGES_REQUIRED,
    GateOutcome.BLOCKED_NON_CORRECTABLE: WorkflowState.FAILED,
}
_ROUTED_STATES = frozenset(_TARGET_BY_OUTCOME.values()) | {WorkflowState.REVIEW_PASSED}


class CiStepError(Exception):
    """The step cannot run for this workflow (wrong state, unknown workflow)."""


class WorkspaceProvider(Protocol):
    """Supplies the code to validate: a checkout of what the engineering run produced.

    ``open`` returns a context manager yielding the host path of the checkout (inside the
    factory workspace root, which the sandbox enforces) and cleaning it up on exit. How the code
    is obtained, for example by cloning the pushed branch at the recorded commit, is the
    provider's business; the step does not know.
    """

    def open(
        self, workflow_id: uuid.UUID, engineering_run: Artefact
    ) -> AbstractContextManager[Path]: ...


class StaticWorkspaceProvider:
    """A provider that always yields the same existing directory (tests and local runs)."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)

    @contextmanager
    def open(self, workflow_id: uuid.UUID, engineering_run: Artefact):  # type: ignore[no-untyped-def]
        yield self._path


class StepOutcome(enum.StrEnum):
    ROUTED = "routed"  # this call evaluated the gate and moved the workflow
    ALREADY_ROUTED = "already_routed"  # the workflow had been routed before; nothing changed


@dataclass(frozen=True, slots=True)
class CiStepResult:
    workflow_id: uuid.UUID
    iteration: int | None
    decision: GateDecision
    from_state: WorkflowState
    to_state: WorkflowState
    outcome: StepOutcome
    ran_validation: bool  # False when an existing result for the iteration was reused
    error: str | None = None  # why no result could be produced, if that happened

    @property
    def ci_result_artefact_id(self) -> str | None:
        return self.decision.ci_result_artefact_id


def _announce_start(progress: ProgressSink | None) -> Callable[[Any], None] | None:
    if progress is None:
        return None

    def start(check: Any) -> None:
        try:
            where = f" in {check.working_directory}" if check.working_directory != "." else ""
            progress.line("ci", f"running {check.name}: {check.command}{where}")
        except Exception:  # noqa: BLE001 - an observer must not break the run it watches
            pass

    return start


def _announce_done(progress: ProgressSink | None) -> Callable[[Any], None] | None:
    if progress is None:
        return None

    def done(result: Any) -> None:
        try:
            took = f" ({result.duration_seconds:.0f}s)" if result.duration_seconds >= 1 else ""
            progress.line("ci", f"{result.name}: {result.status.value}{took}")
        except Exception:  # noqa: BLE001 - an observer must not break the run it watches
            pass

    return done


class CiStepService:
    def __init__(
        self,
        db: Session,
        *,
        runner: SandboxRunner | None,
        workspaces: WorkspaceProvider,
        gate_policy: GatePolicy = GatePolicy(),  # noqa: B008 - frozen, immutable default
        config_loader: Callable[[str], ValidationConfig] = load_validation_config,
        image: str | None = None,
        network_mode: NetworkMode = NetworkMode.NONE,
        known_secrets: Iterable[str] = (),
        host_checks_for: Callable[[uuid.UUID, Artefact], Sequence[HostCheck]] | None = None,
        install_runner: SandboxRunner | None = None,
        progress: ProgressSink | None = None,
        baseline_cache: BaselineCache | None = None,
        compare_with_base: bool = True,
    ) -> None:
        self._progress = progress
        # A failed optional check is run once more on the base commit to tell "already failing"
        # from "this change broke it" (validation_engine.baseline).
        self._baseline_cache = baseline_cache
        self._compare_with_base = compare_with_base
        self._db = db
        self._host_checks_for = host_checks_for
        self._install_runner = install_runner
        self._runner = runner
        self._workspaces = workspaces
        self._policy = gate_policy
        self._config_loader = config_loader
        self._image = image
        self._network_mode = network_mode
        self._secrets = [s for s in known_secrets if s]
        self._artefacts = ArtefactService(db)
        self._audit = AuditService(db)

    # ----- the step ---------------------------------------------------------------------

    @in_stage("ci")
    def run(self, workflow_id: uuid.UUID) -> CiStepResult:
        workflow = self._db.get(Workflow, workflow_id)
        if workflow is None:
            raise CiStepError(f"workflow {workflow_id} not found")
        start_state = workflow.current_state
        run = current_engineering_run(self._artefacts, workflow_id)

        if start_state is not WorkflowState.CI_RUNNING:
            return self._already_routed(workflow, run)

        iteration = run.content.get("iteration") if run is not None else None
        error: str | None = None
        ran = False
        existing = self._existing_result(workflow_id, run, iteration)
        if existing is None and run is not None and isinstance(iteration, int):
            try:
                self._validate(workflow, run, iteration)
                ran = True
            except Exception as exc:  # noqa: BLE001 - becomes a FAILED workflow, never a stuck one
                error = default_redactor.redact(f"{type(exc).__name__}: {exc}")
                logger.exception("CI validation produced no result for workflow %s", workflow_id)
        elif run is None:
            error = "the workflow has no engineering run to validate"
        elif existing is None:
            error = "the engineering run records no valid iteration"

        decision = evaluate_workflow_gate(self._db, workflow_id, policy=self._policy)
        self._record_decision(workflow, decision, error=error, reused=existing is not None)
        to_state = self._route(workflow, decision, error=error)
        self._db.commit()
        return CiStepResult(
            workflow_id=workflow_id,
            iteration=decision.iteration,
            decision=decision,
            from_state=start_state,
            to_state=to_state,
            outcome=StepOutcome.ROUTED,
            ran_validation=ran,
            error=error,
        )

    # ----- pieces -----------------------------------------------------------------------

    def _existing_result(
        self, workflow_id: uuid.UUID, run: Artefact | None, iteration: Any
    ) -> Artefact | None:
        """A result for this iteration that judged this engineering run, if one is stored."""
        if run is None or not isinstance(iteration, int):
            return None
        row = ci_result_for_iteration(self._artefacts, workflow_id, iteration)
        if row is None or row.content.get("iteration") != iteration:
            return None
        if (
            row.content.get("source_engineering_run_id") != str(run.artefact_id)
            or row.content.get("source_engineering_run_version") != run.version
        ):
            return None  # it judged an older run: validate the current one
        return row

    def _validate(self, workflow: Workflow, run: Artefact, iteration: int) -> None:
        repository = (run.content.get("repository") or {}).get("name")
        if not isinstance(repository, str) or not repository:
            raise CiStepError("the engineering run does not name its repository")
        config = self._config_loader(repository)
        host_checks = (
            list(self._host_checks_for(workflow.workflow_id, run)) if self._host_checks_for else []
        )
        names = ", ".join(c.name for c in config.checks)
        progress = self._progress
        with (
            reported_step(
                progress,
                "ci",
                f"Running the repository's {len(config.checks)} check(s) in the sandbox: {names}",
            ) as step,
            self._workspaces.open(workflow.workflow_id, run) as workspace,
        ):
            recorded = run_and_record_validation(
                self._db,
                workflow.workflow_id,
                workspace,
                config,
                iteration,
                run.artefact_id,
                self._runner,
                image=self._image,
                network_mode=self._network_mode,
                known_secrets=self._secrets,
                host_checks=host_checks,
                install_runner=self._install_runner,
                on_check_start=_announce_start(progress),
                on_check_done=_announce_done(progress),
                baseline=self._baseline(workflow, run, config, workspace, repository),
            )
            bad = [c.name for c in recorded.run.checks if c.required and not c.passed]
            step.ok = not bad
            step.result = (
                "all required checks passed"
                if not bad
                else "required checks failed: " + ", ".join(bad)
            )

    def _baseline(
        self,
        workflow: Workflow,
        run: Artefact,
        config: ValidationConfig,
        workspace: Path,
        repository: str,
    ) -> Callable[[ValidationRunResult], ValidationRunResult] | None:
        """Re-runs failed optional checks on the run's base commit (None when switched off)."""
        base_sha = run.content.get("base_sha_after") or run.content.get("base_sha_before")
        if not self._compare_with_base or not isinstance(base_sha, str) or not base_sha:
            return None
        progress = self._progress

        def run_checks(path: Path, subset: ValidationConfig) -> ValidationRunResult:
            return run_validation(
                path,
                subset,
                self._runner,
                workflow_id=str(workflow.workflow_id),
                run_id=f"base-{uuid.uuid4().hex[:8]}",
                image=self._image,
                network_mode=self._network_mode,
                install_runner=self._install_runner,
            )

        def compare(result: ValidationRunResult) -> ValidationRunResult:
            names = [c.name for c in failed_optional(result, config)]
            if not names:
                return result
            with reported_step(
                progress,
                "ci",
                f"Checking whether {', '.join(names)} also fails on the base branch "
                f"({base_sha[:8]}), so a problem the change did not cause is not blamed on it",
            ) as step:
                annotated = annotate_with_base(
                    result,
                    config,
                    Path(workspace),
                    repository=repository,
                    base_sha=base_sha,
                    run_checks=run_checks,
                    image=self._image,
                    cache=self._baseline_cache,
                )
                marks = {c.name: c.fails_on_base for c in annotated.checks if c.name in names}
                step.ok = True
                step.result = "; ".join(
                    f"{n}: "
                    + {True: "already failing before", False: "passes on base", None: "unknown"}[v]
                    for n, v in marks.items()
                )
            return annotated

        return compare

    def _record_decision(
        self, workflow: Workflow, decision: GateDecision, *, error: str | None, reused: bool
    ) -> None:
        self._audit.record(
            workflow_id=workflow.workflow_id,
            event_type=AuditEventType.CI_GATE_EVALUATED,
            actor_type=AuditActorType.SYSTEM,
            actor_id=ACTOR_ID,
            metadata={
                "event": "ci_gate_evaluated",
                "workflow_id": str(workflow.workflow_id),
                "iteration": decision.iteration,
                "ci_result_artefact_id": decision.ci_result_artefact_id,
                "ci_result_version": decision.ci_result_version,
                "outcome": decision.outcome.value,
                "reason": decision.reason,
                "failure_category": decision.failure_category,
                "blocking_checks": [b.to_dict() for b in decision.blocking],
                "warnings": [w.to_dict() for w in decision.warnings],
                "reused_existing_result": reused,
                "error": error,
            },
        )

    def _route(
        self, workflow: Workflow, decision: GateDecision, *, error: str | None
    ) -> WorkflowState:
        target = _TARGET_BY_OUTCOME[decision.outcome]
        from_state = workflow.current_state
        machine = WorkflowStateMachine(
            [
                make_audit_listener(
                    self._db,
                    actor_id=ACTOR_ID,
                    extra_metadata={
                        "ci_result_artefact_id": decision.ci_result_artefact_id,
                        "iteration": decision.iteration,
                        "gate_outcome": decision.outcome.value,
                        "failure_category": decision.failure_category,
                    },
                )
            ],
            ci_gate_policy=self._policy,
        )
        machine.transition(self._db, workflow, target)
        checkpoints = CheckpointService(self._db)
        if target is WorkflowState.FAILED:
            checkpoints.create(
                workflow.workflow_id,
                WorkflowState.FAILED,
                status=CheckpointStatus.FAILED,
                iteration_count=workflow.iteration_count,
                error_message=decision.reason[:500],
                orchestrator_context={
                    "step": "ci",
                    "iteration": decision.iteration,
                    "failure_category": decision.failure_category,
                    "last_valid_state": str(from_state),
                    "ci_result_artefact_id": decision.ci_result_artefact_id,
                    "gate_outcome": decision.outcome.value,
                    "error": error,
                },
            )
        else:
            checkpoints.create(
                workflow.workflow_id,
                target,
                iteration_count=workflow.iteration_count,
                artefact_refs=(
                    [uuid.UUID(decision.ci_result_artefact_id)]
                    if decision.ci_result_artefact_id
                    else None
                ),
                orchestrator_context={
                    "step": "ci",
                    "iteration": decision.iteration,
                    "gate_outcome": decision.outcome.value,
                },
            )
        return target

    def _already_routed(self, workflow: Workflow, run: Artefact | None) -> CiStepResult:
        """Re-entry after the workflow was routed (or when it never was in ``CI_RUNNING``)."""
        state = workflow.current_state
        iteration = run.content.get("iteration") if run is not None else None
        if (
            state not in _ROUTED_STATES
            or run is None
            or self._existing_result(workflow.workflow_id, run, iteration) is None
        ):
            raise CiStepError(
                f"the CI step needs a workflow in CI_RUNNING, not {state} "
                f"(workflow {workflow.workflow_id})"
            )
        decision = evaluate_workflow_gate(self._db, workflow.workflow_id, policy=self._policy)
        return CiStepResult(
            workflow_id=workflow.workflow_id,
            iteration=decision.iteration,
            decision=decision,
            from_state=state,
            to_state=state,
            outcome=StepOutcome.ALREADY_ROUTED,
            ran_validation=False,
        )


__all__ = [
    "ACTOR_ID",
    "CiStepError",
    "CiStepResult",
    "CiStepService",
    "StaticWorkspaceProvider",
    "StepOutcome",
    "WorkspaceProvider",
]
