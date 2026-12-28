"""The CI gate: may the workflow proceed, judged only from the stored CI result?

Pure and deterministic (FR-10, Decision 5): no LLM, no database, no orchestrator, no I/O. It
takes the content of a ``CI_RESULT`` artefact and says whether the workflow may go on to review,
must go back to Engineering, or must stop. AI review can never override it.

Rules
-----
* **Passed** only if every ``required`` check has status ``passed`` (and at least one check is
  required: a result that required nothing proves nothing).
* A required check that **failed** (or was killed for memory or disk) blocks, and is
  **correctable**: the code is at fault, so Engineering can try again.
* A required check that **timed out** blocks. Whether that is correctable is policy
  (``GatePolicy.required_timeout_correctable``); the default is correctable, because a timeout
  is usually the code's fault (a hang, a slow loop) and the correction loop is bounded.
* A required check that was **skipped** blocks: skipped never counts as passed. It is as
  correctable as the failure that caused the skip; a skip with no cause is not correctable.
* A check the sandbox could not run (**error**) or that policy refused (**rejected**) blocks
  as **non-correctable**, required or not: editing code cannot fix infrastructure or the
  validation config, and a run with a hole in it proves nothing.
* A failed or timed-out **optional** check does not block; it is carried as a warning.
* **Fail closed**: a missing result, one that does not match the schema, one for another
  iteration, or one that judged an engineering run other than the expected one, blocks as
  non-correctable. There is no path from "could not tell" to "passed".

Non-correctable blocks route to ``FAILED`` with the failure category preserved
(``GateDecision.failure_category``); correctable blocks route back to Engineering.
"""

from __future__ import annotations

import enum
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from gtaf_factory.schemas.ci_result import CheckKind, CheckStatus, CiResultArtefact, RunStatus


class GateOutcome(enum.StrEnum):
    PASSED = "passed"
    BLOCKED_CORRECTABLE = "blocked_correctable"
    BLOCKED_NON_CORRECTABLE = "blocked_non_correctable"


class BlockCode(enum.StrEnum):
    """Why something blocks. Check-level codes first, then the fail-closed gate-level ones."""

    REQUIRED_CHECK_FAILED = "REQUIRED_CHECK_FAILED"
    REQUIRED_CHECK_TIMED_OUT = "REQUIRED_CHECK_TIMED_OUT"
    REQUIRED_CHECK_SKIPPED = "REQUIRED_CHECK_SKIPPED"
    SANDBOX_ERROR = "SANDBOX_ERROR"
    POLICY_REJECTED = "POLICY_REJECTED"
    NO_REQUIRED_CHECKS = "NO_REQUIRED_CHECKS"
    CI_RESULT_MISSING = "CI_RESULT_MISSING"
    CI_RESULT_INVALID = "CI_RESULT_INVALID"
    CI_RESULT_STALE = "CI_RESULT_STALE"


@dataclass(frozen=True, slots=True)
class GatePolicy:
    """The only knob: how a timeout of a required check is treated."""

    required_timeout_correctable: bool = True


@dataclass(frozen=True, slots=True)
class BlockingCheck:
    """One reason the gate is blocked (a check, or the result as a whole)."""

    code: BlockCode
    correctable: bool
    reason: str
    check: str | None = None  # None for gate-level reasons
    kind: CheckKind | None = None
    status: CheckStatus | None = None
    failure_category: str | None = None  # a CiFailureCategory value, or the BlockCode value

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "correctable": self.correctable,
            "reason": self.reason,
            "check": self.check,
            "kind": self.kind.value if self.kind else None,
            "status": self.status.value if self.status else None,
            "failure_category": self.failure_category,
        }


@dataclass(frozen=True, slots=True)
class GateWarning:
    """A failed or timed-out optional check: reported, never blocking."""

    check: str
    status: CheckStatus
    failure_category: str | None
    reason: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "check": self.check,
            "status": self.status.value,
            "failure_category": self.failure_category,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class GateDecision:
    outcome: GateOutcome
    reason: str
    iteration: int | None  # the iteration the gate was asked about
    ci_result_artefact_id: str | None = None  # the CI result's lineage ID, if there was one
    ci_result_version: int | None = None
    failure_category: str | None = None  # of the primary blocker; None when passed
    blocking: tuple[BlockingCheck, ...] = field(default_factory=tuple)
    warnings: tuple[GateWarning, ...] = field(default_factory=tuple)

    @property
    def passed(self) -> bool:
        return self.outcome is GateOutcome.PASSED

    @property
    def correctable(self) -> bool:
        return self.outcome is GateOutcome.BLOCKED_CORRECTABLE

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready form, for audit metadata."""
        return {
            "outcome": self.outcome.value,
            "reason": self.reason,
            "iteration": self.iteration,
            "ci_result_artefact_id": self.ci_result_artefact_id,
            "ci_result_version": self.ci_result_version,
            "failure_category": self.failure_category,
            "blocking": [b.to_dict() for b in self.blocking],
            "warnings": [w.to_dict() for w in self.warnings],
        }


def evaluate_ci_gate(
    ci_result: Mapping[str, Any] | CiResultArtefact | None,
    *,
    expected_iteration: int | None,
    artefact_id: str | None = None,
    artefact_version: int | None = None,
    expected_engineering_run: tuple[str, int] | None = None,
    policy: GatePolicy = GatePolicy(),  # noqa: B008 - frozen, immutable default
) -> GateDecision:
    """Decide from ``ci_result`` (the stored artefact content) whether the workflow may proceed.

    ``expected_iteration`` is the iteration being gated; a result for another iteration blocks.
    ``expected_engineering_run`` is ``(lineage id, version)`` of the engineering run whose code
    is being gated; when given, a result that judged a different run (or version) blocks.
    ``artefact_id`` / ``artefact_version`` identify the stored result and are echoed back in the
    decision so it can be cited.
    """

    def gate_level(code: BlockCode, reason: str) -> GateDecision:
        return GateDecision(
            outcome=GateOutcome.BLOCKED_NON_CORRECTABLE,
            reason=reason,
            iteration=expected_iteration,
            ci_result_artefact_id=artefact_id,
            ci_result_version=artefact_version,
            failure_category=code.value,
            blocking=(
                BlockingCheck(
                    code=code,
                    correctable=False,
                    reason=reason,
                    failure_category=code.value,
                ),
            ),
        )

    if expected_iteration is None:
        return gate_level(
            BlockCode.CI_RESULT_MISSING, "no iteration to gate: the workflow has no engineering run"
        )
    if ci_result is None:
        return gate_level(
            BlockCode.CI_RESULT_MISSING,
            f"no CI result has been recorded for iteration {expected_iteration}",
        )

    try:
        result = (
            ci_result
            if isinstance(ci_result, CiResultArtefact)
            else CiResultArtefact.model_validate(ci_result)
        )
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first["loc"]) or "<root>"
        return gate_level(
            BlockCode.CI_RESULT_INVALID,
            f"the CI result does not match its schema ({len(exc.errors())} problem(s); "
            f"first: {where}: {first['msg']})",
        )

    if result.iteration != expected_iteration:
        return gate_level(
            BlockCode.CI_RESULT_STALE,
            f"the CI result is for iteration {result.iteration}, not {expected_iteration}",
        )
    if expected_engineering_run is not None:
        run_id, run_version = expected_engineering_run
        if (
            result.source_engineering_run_id != run_id
            or result.source_engineering_run_version != run_version
        ):
            return gate_level(
                BlockCode.CI_RESULT_STALE,
                "the CI result judged a different engineering run than the current one "
                f"(judged {result.source_engineering_run_id} v"
                f"{result.source_engineering_run_version}, current {run_id} v{run_version})",
            )

    blocking: list[BlockingCheck] = []
    warnings: list[GateWarning] = []
    skipped_required: list[Any] = []
    for check in result.checks:
        if check.status is CheckStatus.PASSED:
            continue
        category = check.failure_category.value if check.failure_category else None
        reason = check.failure_reason or f"'{check.name}' is {check.status.value}"
        if check.status is CheckStatus.SKIPPED:
            if check.required:
                skipped_required.append(check)
            else:
                warnings.append(GateWarning(check.name, check.status, category, reason))
            continue
        if check.status is CheckStatus.ERROR:
            blocking.append(_block(check, BlockCode.SANDBOX_ERROR, False, category, reason))
        elif check.status is CheckStatus.REJECTED:
            blocking.append(_block(check, BlockCode.POLICY_REJECTED, False, category, reason))
        elif not check.required:  # failed or timed out, but optional
            warnings.append(GateWarning(check.name, check.status, category, reason))
        elif check.status is CheckStatus.TIMED_OUT:
            blocking.append(
                _block(
                    check,
                    BlockCode.REQUIRED_CHECK_TIMED_OUT,
                    policy.required_timeout_correctable,
                    category,
                    reason,
                )
            )
        else:  # FAILED
            blocking.append(_block(check, BlockCode.REQUIRED_CHECK_FAILED, True, category, reason))

    # A skip is as correctable as the failure behind it; with no failure behind it, nobody
    # can say why the check did not run, so it is not correctable.
    cause_exists = bool(blocking)
    cause_correctable = cause_exists and all(b.correctable for b in blocking)
    for check in skipped_required:
        reason = check.failure_reason or f"'{check.name}' was skipped"
        blocking.append(
            _block(
                check,
                BlockCode.REQUIRED_CHECK_SKIPPED,
                cause_correctable,
                None,
                f"required check '{check.name}' did not run: {reason}",
            )
        )

    if not blocking and not result.required_checks:
        return gate_level(
            BlockCode.NO_REQUIRED_CHECKS,
            "the CI result has no required checks, so it proves nothing",
        )
    if not blocking and result.status is not RunStatus.PASSED:
        return gate_level(
            BlockCode.CI_RESULT_INVALID,
            f"the CI result has status '{result.status.value}' but no blocking check",
        )

    if not blocking:
        return GateDecision(
            outcome=GateOutcome.PASSED,
            reason=f"all {len(result.required_checks)} required checks passed",
            iteration=expected_iteration,
            ci_result_artefact_id=artefact_id,
            ci_result_version=artefact_version,
            warnings=tuple(warnings),
        )

    non_correctable = [b for b in blocking if not b.correctable]
    outcome = (
        GateOutcome.BLOCKED_NON_CORRECTABLE if non_correctable else GateOutcome.BLOCKED_CORRECTABLE
    )
    primary = (non_correctable or blocking)[0]
    names = ", ".join(b.check for b in blocking if b.check)
    return GateDecision(
        outcome=outcome,
        reason=f"blocked by {len(blocking)} check(s): {names}; first: {primary.reason}",
        iteration=expected_iteration,
        ci_result_artefact_id=artefact_id,
        ci_result_version=artefact_version,
        failure_category=primary.failure_category or primary.code.value,
        blocking=tuple(blocking),
        warnings=tuple(warnings),
    )


def _block(
    check: Any,
    code: BlockCode,
    correctable: bool,
    category: str | None,
    reason: str,
) -> BlockingCheck:
    return BlockingCheck(
        code=code,
        correctable=correctable,
        reason=reason,
        check=check.name,
        kind=check.kind,
        status=check.status,
        failure_category=category,
    )


__all__ = [
    "BlockCode",
    "BlockingCheck",
    "GateDecision",
    "GateOutcome",
    "GatePolicy",
    "GateWarning",
    "evaluate_ci_gate",
]
