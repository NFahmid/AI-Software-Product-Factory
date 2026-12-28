"""Run the validation engine and record the outcome: ``CI_RESULT`` artefact plus audit events.

``run_and_record_validation`` is the one call the ``CI_RUNNING`` step makes. It runs the pure
engine (``validation_engine.run_validation``), builds the CI result, validates it against its
schema through the existing validation layer (FR-20), stores it through the artefact store
(FR-15) and writes audit events (FR-16). The engine itself stays independent of all of this.

What is stored, per run:

* a ``CI_RESULT`` artefact. One lineage per workflow; every run is a *new version* of it, never an
  overwrite, so earlier iterations stay available. ``parent_ids`` is the ``ENGINEERING_RUN``
  lineage whose code was validated (Story -> Design -> Engineering Run -> CI Result).
* a ``CODE_EXECUTION_RESULT`` artefact holding the full redacted logs (child of the same
  engineering run, referenced from the CI result by ``full_logs_artefact_id``). It is written
  first so the CI result can name it.

Audit events (actor ``validation_engine``; every one carries ``workflow_id``, ``iteration`` and
``run_id``): ``VALIDATION_STARTED``; ``VALIDATION_CHECK_COMPLETED`` per check as it finishes;
``FAILURE`` when the run did not pass or recording itself broke; ``VALIDATION_COMPLETED`` last.
The store's own ``ARTEFACT_CREATED`` / ``ARTEFACT_VERSION_CREATED`` events appear in between.

Transactions: the started event and each check event are committed as they happen, so progress
survives a crash; the artefacts and the closing events are committed together at the end.

This module imports no LangGraph and none of ``gtaf_factory.orchestrator.graph``/the state machine; it uses
only the artefact store, audit service and validation layer of ``orchestrator``.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.factory_common.redaction import default_redactor, get_logger
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.validation import ArtefactValidator, ValidationContext
from gtaf_factory.sandbox.policies import NetworkMode
from gtaf_factory.schemas.ci_result import CheckStatus, CiLogsArtefact, RunStatus
from gtaf_factory.validation_engine.ci_result import build_ci_result_content, build_logs_content
from gtaf_factory.validation_engine.config import CheckConfig, ValidationConfig
from gtaf_factory.validation_engine.models import CheckResult, ValidationRunResult
from gtaf_factory.validation_engine.runner import SandboxRunner, run_validation

logger = get_logger(__name__)

ACTOR_ID = "validation_engine"
LOGS_SCHEMA_NAME = "ci-result-logs"
#: A check run on the host on the validated checkout: ``(result, structured findings)`` or None.
HostCheck = Callable[[Path], tuple[CheckResult, list[dict[str, Any]]] | None]


class InvalidEngineeringRunError(Exception):
    """``parent_artefact_id`` is not an ``ENGINEERING_RUN`` artefact of this workflow."""


class CiResultInvalidError(Exception):
    """The built CI result failed schema validation, so it was not stored.

    ``errors`` is the validation layer's error list (also written to the audit trail);
    ``run`` is the engine's result, so the caller does not lose what was learned.
    """

    def __init__(self, message: str, errors: list[dict[str, str]], run: ValidationRunResult):
        super().__init__(message)
        self.errors = errors
        self.run = run


@dataclass(frozen=True)
class RecordedValidation:
    run: ValidationRunResult
    ci_result: Artefact  # the new version of the workflow's CI_RESULT lineage
    logs: Artefact  # the full redacted logs of this run
    run_id: str

    @property
    def ci_result_artefact_id(self) -> uuid.UUID:
        """The lineage ID a reviewer cites (``Artefact.artefact_id``)."""
        return self.ci_result.artefact_id


def run_and_record_validation(
    db: Session,
    workflow_id: uuid.UUID,
    workspace: Path | str,
    config: ValidationConfig,
    iteration: int,
    parent_artefact_id: uuid.UUID,
    runner: SandboxRunner | None = None,
    *,
    image: str | None = None,
    network_mode: NetworkMode = NetworkMode.NONE,
    known_secrets: Iterable[str] = (),
    run_id: str | None = None,
    host_checks: Sequence[HostCheck] = (),
    install_runner: SandboxRunner | None = None,
    on_check_start: Callable[[CheckConfig], None] | None = None,
    on_check_done: Callable[[CheckResult], None] | None = None,
    baseline: Callable[[ValidationRunResult], ValidationRunResult] | None = None,
) -> RecordedValidation:
    """Validate ``workspace`` against ``config`` and record the result.

    ``parent_artefact_id`` is the lineage ID of the ``ENGINEERING_RUN`` artefact that produced the
    code in ``workspace``. ``iteration`` is the correction-loop iteration. ``known_secrets`` are
    exact credential values to mask in addition to the pattern-based redaction. Commits ``db``.

    Raises ``InvalidEngineeringRunError`` before anything is recorded if the parent is wrong, and
    ``CiResultInvalidError`` if the built result does not pass its schema (nothing is stored; a
    ``FAILURE`` event carries the errors). A check that fails is *not* an exception: it is a
    result.

    ``host_checks`` run on the host after the sandbox checks, on the same checkout (the UI
    consistency check, ``gtaf_factory.orchestrator.ui_check``). Each returns a ``CheckResult`` that joins the
    run like any other check, plus structured findings stored with the result; a host check that
    returns None adds nothing.
    ``baseline`` runs last, on the same checkout, and may add to the run what is only known by
    comparing with the base commit (``validation_engine.baseline``: whether a failed optional check
    was already failing). It must not raise; it never changes a check's status.
    """
    secrets = [s for s in known_secrets if s]
    artefacts = ArtefactService(db)
    parent = _require_engineering_run(artefacts, workflow_id, parent_artefact_id)
    run_id = run_id or f"val-{uuid.uuid4().hex[:8]}"
    context = _Recorder(db, workflow_id, iteration, run_id)

    context.event(
        AuditEventType.VALIDATION_STARTED,
        "validation_started",
        engineering_run_artefact_id=str(parent.artefact_id),
        engineering_run_version=parent.version,
        checks=[c.name for c in config.checks],
        required_checks=[c.name for c in config.checks if c.required],
        network_mode=network_mode.value,
        image=image,
    )
    db.commit()

    def on_check(check: CheckResult) -> None:
        context.event(
            AuditEventType.VALIDATION_CHECK_COMPLETED,
            "validation_check_completed",
            check=check.name,
            kind=check.kind.value,
            required=check.required,
            status=check.status.value,
            exit_code=check.exit_code,
            duration_seconds=round(check.duration_seconds, 3),
            failure_category=check.failure_category.value if check.failure_category else None,
            failure_reason=check.failure_reason,
        )
        db.commit()
        if on_check_done is not None:
            on_check_done(check)

    try:
        run = run_validation(
            workspace,
            config,
            runner,
            workflow_id=str(workflow_id),
            run_id=run_id,
            image=image,
            network_mode=network_mode,
            install_runner=install_runner,
            on_check_complete=on_check,
            on_check_start=on_check_start,
        )
    except Exception as exc:
        context.fail("validation_crashed", f"{type(exc).__name__}: {exc}")
        raise
    if host_checks:
        run = _with_host_checks(run, Path(workspace), host_checks, on_check)
    if baseline is not None:
        run = baseline(run)

    try:
        recorded = _store(
            db, artefacts, context, run, parent, secrets, image=image, network_mode=network_mode
        )
    except CiResultInvalidError:
        raise
    except Exception as exc:
        db.rollback()
        context.fail("validation_recording_failed", f"{type(exc).__name__}: {exc}")
        raise
    return recorded


def _with_host_checks(
    run: ValidationRunResult,
    workspace: Path,
    host_checks: Sequence[HostCheck],
    on_check: Callable[[CheckResult], None],
) -> ValidationRunResult:
    """``run`` with the host checks' results appended and the run status recomputed."""
    checks = list(run.checks)
    findings: list[dict[str, Any]] = list(run.ui_findings)
    for host_check in host_checks:
        produced = host_check(workspace)
        if produced is None:
            continue
        result, found = produced
        on_check(result)
        checks.append(result)
        findings.extend(found)
    if any(c.status is CheckStatus.ERROR for c in checks):
        status = RunStatus.ERROR
    elif any(c.required and not c.passed for c in checks):
        status = RunStatus.FAILED
    else:
        status = RunStatus.PASSED
    return run.model_copy(
        update={
            "checks": checks,
            "status": status,
            "ui_findings": findings,
            "ended_at": max([run.ended_at, *(c.ended_at for c in checks if c.ended_at)]),
        }
    )


def _store(
    db: Session,
    artefacts: ArtefactService,
    context: _Recorder,
    run: ValidationRunResult,
    parent: Artefact,
    secrets: list[str],
    *,
    image: str | None,
    network_mode: NetworkMode,
) -> RecordedValidation:
    workflow_id = context.workflow_id
    logs_content = build_logs_content(
        run,
        workflow_id=str(workflow_id),
        run_id=context.run_id,
        iteration=context.iteration,
        known_secrets=secrets,
    )
    _validate_logs(logs_content, context, run)
    logs = artefacts.create(
        workflow_id,
        ArtefactType.CODE_EXECUTION_RESULT,
        logs_content,
        produced_by=ACTOR_ID,
        status=ArtefactStatus.DRAFT,
        parent_ids=[parent.artefact_id],
        actor_type=AuditActorType.SYSTEM,
    )

    content = build_ci_result_content(
        run,
        workflow_id=str(workflow_id),
        run_id=context.run_id,
        iteration=context.iteration,
        source_engineering_run_id=str(parent.artefact_id),
        source_engineering_run_version=parent.version,
        image=image,
        network_mode=network_mode.value,
        full_logs_artefact_id=str(logs.artefact_id),
        known_secrets=secrets,
    )
    result = ArtefactValidator().validate(
        ArtefactType.CI_RESULT, content, ValidationContext(artefact_repository=artefacts)
    )
    if not result.valid:
        errors = [e.to_dict() for e in result.errors]
        db.rollback()  # drops the logs artefact: a CI result that cannot be stored has no logs
        context.fail(
            "ci_result_invalid",
            "the CI result failed schema validation and was not stored",
            validation_errors=errors[:25],
        )
        raise CiResultInvalidError("the CI result failed schema validation", errors, run)

    lineage = _ci_lineage(artefacts, workflow_id)
    if lineage is None:
        ci_result = artefacts.create(
            workflow_id,
            ArtefactType.CI_RESULT,
            content,
            produced_by=ACTOR_ID,
            status=ArtefactStatus.DRAFT,
            parent_ids=[parent.artefact_id],
            actor_type=AuditActorType.SYSTEM,
        )
    else:
        ci_result = artefacts.create_version(
            lineage,
            content,
            produced_by=ACTOR_ID,
            status=ArtefactStatus.DRAFT,
            actor_type=AuditActorType.SYSTEM,
            parent_ids=[parent.artefact_id],
        )

    failed = [c for c in run.checks if c.required and c.status is not CheckStatus.PASSED]
    if run.status is not RunStatus.PASSED:
        context.event(
            AuditEventType.FAILURE,
            "validation_failed",
            status=run.status.value,
            ci_result_artefact_id=str(ci_result.artefact_id),
            failed_required_checks=[
                {
                    "check": c.name,
                    "status": c.status.value,
                    "failure_category": c.failure_category.value if c.failure_category else None,
                    "failure_reason": c.failure_reason,
                }
                for c in failed
            ],
        )
    context.event(
        AuditEventType.VALIDATION_COMPLETED,
        "validation_completed",
        status=run.status.value,
        counts=content["counts"],
        failed_required_checks=run.required_failures,
        duration_seconds=content["duration_seconds"],
        ci_result_artefact_id=str(ci_result.artefact_id),
        ci_result_version=ci_result.version,
        logs_artefact_id=str(logs.artefact_id),
        content_hash=ci_result.content_hash,
    )
    db.commit()
    logger.info(
        "validation %s for workflow %s iteration %s: %s (CI_RESULT v%s)",
        context.run_id,
        workflow_id,
        context.iteration,
        run.status.value,
        ci_result.version,
    )
    return RecordedValidation(run=run, ci_result=ci_result, logs=logs, run_id=context.run_id)


# ----- helpers --------------------------------------------------------------------------------


class _Recorder:
    """Writes this run's audit events (always with workflow, iteration and run id)."""

    def __init__(self, db: Session, workflow_id: uuid.UUID, iteration: int, run_id: str) -> None:
        self._audit = AuditService(db)
        self._db = db
        self.workflow_id = workflow_id
        self.iteration = iteration
        self.run_id = run_id

    def event(self, event_type: AuditEventType, name: str, **metadata: Any) -> None:
        self._audit.record(
            workflow_id=self.workflow_id,
            event_type=event_type,
            actor_type=AuditActorType.SYSTEM,
            actor_id=ACTOR_ID,
            metadata={
                "event": name,
                "workflow_id": str(self.workflow_id),
                "iteration": self.iteration,
                "run_id": self.run_id,
                **default_redactor.redact_obj(metadata),
            },
        )

    def fail(self, name: str, message: str, **metadata: Any) -> None:
        """Best-effort ``FAILURE`` event: a failure here must not hide the original error."""
        try:
            self.event(AuditEventType.FAILURE, name, message=message, **metadata)
            self._db.commit()
        except Exception:
            logger.exception("could not record the %s audit event", name)
            self._db.rollback()


def _require_engineering_run(
    artefacts: ArtefactService, workflow_id: uuid.UUID, artefact_id: uuid.UUID
) -> Artefact:
    try:
        parent = artefacts.get_latest_version(artefact_id)
    except Exception as exc:
        raise InvalidEngineeringRunError(
            f"engineering run artefact {artefact_id} not found"
        ) from exc
    if parent.workflow_id != workflow_id:
        raise InvalidEngineeringRunError(
            f"artefact {artefact_id} belongs to another workflow than {workflow_id}"
        )
    if parent.type is not ArtefactType.ENGINEERING_RUN:
        raise InvalidEngineeringRunError(
            f"artefact {artefact_id} is a {parent.type.value}, not an ENGINEERING_RUN"
        )
    return parent


def _ci_lineage(artefacts: ArtefactService, workflow_id: uuid.UUID) -> uuid.UUID | None:
    """The workflow's single CI_RESULT lineage, if a run was recorded before."""
    for artefact in artefacts.get_for_workflow(workflow_id):
        if artefact.type is ArtefactType.CI_RESULT:
            return artefact.artefact_id
    return None


def _validate_logs(
    logs_content: dict[str, Any], context: _Recorder, run: ValidationRunResult
) -> None:
    try:
        CiLogsArtefact.model_validate(logs_content)
    except ValidationError as exc:
        errors = [
            {"path": ".".join(str(p) for p in e["loc"]), "code": e["type"], "message": e["msg"]}
            for e in exc.errors()
        ]
        context.fail(
            "ci_logs_invalid", "the CI logs failed schema validation", validation_errors=errors[:25]
        )
        raise CiResultInvalidError("the CI logs failed schema validation", errors, run) from None
