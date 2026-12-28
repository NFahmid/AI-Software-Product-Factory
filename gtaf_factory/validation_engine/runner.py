"""Run a repository's configured checks, in order, inside the Docker sandbox.

Every check is one ``DockerRunner.run(..., context="validation")`` call, so the
existing machinery does the enforcing: the command allowlist (a disallowed command
never gets a container), the resource limits and timeout ceilings, the network mode
and the read-only ``.git``. Nothing here talks to Docker or runs a command on the host.

Standalone on purpose: no orchestrator or LangGraph imports, no persistence, no audit
or database writes. The ``CI_RUNNING`` step will call ``run_validation`` later.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from gtaf_factory.factory_common.network import wait_if_offline
from gtaf_factory.factory_common.redaction import default_redactor, get_logger
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.sandbox import DockerRunner, SandboxSettings
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from gtaf_factory.sandbox.models import SandboxResult, SandboxSpec, SandboxStatus
from gtaf_factory.sandbox.policies import NetworkMode
from gtaf_factory.schemas.ci_result import FAILED_CATEGORY_BY_KIND
from gtaf_factory.validation_engine.config import CheckConfig, ValidationConfig
from gtaf_factory.validation_engine.models import (
    CheckResult,
    CheckStatus,
    CiFailureCategory,
    RunStatus,
    ValidationRunResult,
)

logger = get_logger(__name__)

DEFAULT_WORKFLOW_ID = "validation"

#: How often an install check (network: proxy) is run when it times out: a stalled download is the
#: network's fault, not the code's, so it is worth one more try before the gate sees it.
INSTALL_ATTEMPTS = 2

#: Outcomes of an install that a lost connection can cause.
_NETWORK_SUSPECT = frozenset({CheckStatus.TIMED_OUT, CheckStatus.FAILED, CheckStatus.ERROR})


class SandboxRunner(Protocol):
    """The part of ``DockerRunner`` this module uses."""

    def run(self, spec: SandboxSpec, *, context: Any = "validation") -> SandboxResult: ...


def build_default_runner() -> DockerRunner:
    """A ``DockerRunner`` governed by the shipped policy files (and ``SANDBOX_*`` settings)."""
    settings = SandboxSettings()
    engine = PolicyEngine.from_directory(workspace_root=settings.factory_workspace_root)
    return DockerRunner(engine, settings=settings)


def run_validation(
    workspace: Path | str,
    config: ValidationConfig,
    runner: SandboxRunner | None = None,
    *,
    workflow_id: str = DEFAULT_WORKFLOW_ID,
    run_id: str | None = None,
    image: str | None = None,
    network_mode: NetworkMode = NetworkMode.NONE,
    install_runner: SandboxRunner | None = None,
    on_check_complete: Callable[[CheckResult], None] | None = None,
    on_check_start: Callable[[CheckConfig], None] | None = None,
    wait_for_network: Callable[[str], bool] = wait_if_offline,
) -> ValidationRunResult:
    """Run every check in ``config`` against ``workspace`` and report each outcome.

    ``workspace`` is the host path of the repository checkout (it must be inside the
    factory workspace root). ``image`` and ``network_mode`` are chosen by the *caller*,
    never by the config: the default image has Python but no Node, and the default
    network is ``none`` (so an ``npm install`` cannot reach a registry).

    A check with ``network: proxy`` (an install check: it fetches the dependencies once, so the
    rest can run offline) runs on ``install_runner``, whose proxy reaches only the package
    registries its operator allowed. Without an ``install_runner`` it runs on ``runner`` with the
    proxy that runner is configured for.

    ``on_check_complete`` is called with each check's result as soon as it is known, in order,
    for skipped checks too. It lets a caller record progress without the engine knowing how.
    ``on_check_start`` is called with each check just before it runs (all of a parallel batch
    first), on the calling thread, so a person can see which check is under way.
    """
    runner = runner or build_default_runner()
    root = Path(workspace)
    run_id = run_id or f"val-{uuid.uuid4().hex[:8]}"
    run_started = datetime.now(UTC)
    run_t0 = time.monotonic()

    results: list[CheckResult] = []
    stop_reason: str | None = None
    for batch in _batches(config.checks):
        if stop_reason is not None:
            for _, check in batch:
                skipped = _skipped(check, stop_reason)
                results.append(skipped)
                if on_check_complete is not None:
                    on_check_complete(skipped)
            continue

        if on_check_start is not None:
            for _, check in batch:
                on_check_start(check)

        def run_one(item: tuple[int, CheckConfig]) -> CheckResult:
            index, check = item
            return _run_check(
                runner,
                check,
                workspace=root,
                workflow_id=workflow_id,
                run_id=f"{run_id}-{index + 1}",
                image=image,
                network_mode=network_mode,
                install_runner=install_runner,
                wait_for_network=wait_for_network,
            )

        if len(batch) == 1:
            batch_results = [run_one(batch[0])]
        else:
            # Neighbouring ``parallel`` checks only read the workspace: run them at the same time.
            # Each is its own container, and the results are collected in the config's order.
            with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                batch_results = list(pool.map(run_one, batch))
        for (_, check), result in zip(batch, batch_results, strict=True):
            results.append(result)
            # On the calling thread, in order: the callback writes to a database session.
            if on_check_complete is not None:
                on_check_complete(result)
            if stop_reason is None:
                stop_reason = _stop_reason(config, check, result)

    return ValidationRunResult(
        status=_run_status(results),
        checks=results,
        started_at=run_started,
        ended_at=datetime.now(UTC),
        duration_seconds=time.monotonic() - run_t0,
    )


def _batches(checks: Sequence[CheckConfig]) -> list[list[tuple[int, CheckConfig]]]:
    """The checks as batches of ``(config index, check)``: neighbouring ``parallel`` checks share a
    batch, every other check is a batch of its own. Order is the config's."""
    batches: list[list[tuple[int, CheckConfig]]] = []
    for index, check in enumerate(checks):
        if check.parallel and batches and batches[-1][-1][1].parallel:
            batches[-1].append((index, check))
        else:
            batches.append([(index, check)])
    return batches


def _run_check(
    runner: SandboxRunner,
    check: CheckConfig,
    *,
    workspace: Path,
    workflow_id: str,
    run_id: str,
    image: str | None,
    network_mode: NetworkMode,
    install_runner: SandboxRunner | None = None,
    wait_for_network: Callable[[str], bool] = wait_if_offline,
) -> CheckResult:
    if check.network != "proxy":
        return _run_once(
            runner,
            check,
            workspace=workspace,
            workflow_id=workflow_id,
            run_id=run_id,
            image=image,
            network_mode=network_mode,
        )
    # An install check fetches packages over the network. A download that stalls says nothing
    # about the code under test, so a timed-out install gets one more attempt, in a new container,
    # before the result counts.
    runner = install_runner or runner

    def once(suffix: str = "") -> CheckResult:
        return _run_once(
            runner,
            check,
            workspace=workspace,
            workflow_id=workflow_id,
            run_id=f"{run_id}{suffix}",
            image=image,
            network_mode=NetworkMode.PROXY,
        )

    result = once()
    # If the machine itself lost its connection, the install failed because of that and not
    # because of anything in the code: wait for the network (growing backoff) and run it again.
    # Such a try is free: it does not count against INSTALL_ATTEMPTS.
    waits = 0
    while result.status in _NETWORK_SUSPECT and wait_for_network(f"the '{check.name}' check"):
        waits += 1
        result = once(f"-net{waits}")
    for attempt in range(2, INSTALL_ATTEMPTS + 1):
        if result.status is not CheckStatus.TIMED_OUT:
            break
        logger.warning(
            "validation check %s timed out after %.0fs; trying again (attempt %d of %d)",
            check.name,
            result.duration_seconds,
            attempt,
            INSTALL_ATTEMPTS,
        )
        result = once(f"-try{attempt}")
    if result.status is CheckStatus.TIMED_OUT and INSTALL_ATTEMPTS > 1:
        reason = (
            f"{result.failure_reason or 'the install timed out'} (tried {INSTALL_ATTEMPTS} times)"
        )
        result = result.model_copy(update={"failure_reason": reason})
    return result


def _run_once(
    runner: SandboxRunner,
    check: CheckConfig,
    *,
    workspace: Path,
    workflow_id: str,
    run_id: str,
    image: str | None,
    network_mode: NetworkMode,
) -> CheckResult:
    started_at = datetime.now(UTC)
    t0 = time.monotonic()
    base: dict[str, Any] = _identity(check)
    base["started_at"] = started_at
    try:
        spec = SandboxSpec(
            workflow_id=workflow_id,
            run_id=run_id,
            workspace_path=workspace,
            command=check.argv,
            workdir=check.workdir,
            image=image,
            env=dict(check.env),
            timeout_seconds=check.timeout_seconds,
            memory=check.memory,
            cpus=check.cpus,
            pids=check.pids,
            network_mode=network_mode,
            git_read_only=True,
            # An install step fills the image's shared package cache; no other check may write it
            # (the sandbox runner honours this only for a validation run on the proxy network).
            cache_writable=network_mode is NetworkMode.PROXY,
        )
        sandbox_result = runner.run(spec, context="validation")
    except SandboxError as err:
        result = _from_error(base, check, err, time.monotonic() - t0)
    else:
        result = _from_sandbox(base, check, sandbox_result)
    logger.info(
        "validation check %s: %s (exit_code=%s, %.1fs)",
        check.name,
        result.status.value,
        result.exit_code,
        result.duration_seconds,
    )
    return result


def _identity(check: CheckConfig) -> dict[str, Any]:
    return {
        "name": check.name,
        "kind": check.resolved_kind,
        "command": check.command,
        "required": check.required,
        "working_directory": check.working_directory,
        "timeout_seconds": check.timeout_seconds,
    }


def _from_error(
    base: dict[str, Any], check: CheckConfig, err: SandboxError, elapsed: float
) -> CheckResult:
    """A sandbox error. POLICY_VIOLATION means refused before any container existed; anything
    else is the sandbox failing, which says nothing about the code under test."""
    if err.category is SandboxFailureCategory.POLICY_VIOLATION:
        rule = err.details.get("rule_id")
        suffix = f" [{rule}]" if rule else ""
        status = CheckStatus.REJECTED
        category = CiFailureCategory.POLICY_VIOLATION
        reason = f"'{check.name}' was refused by policy and not run: {err.message}{suffix}"
    else:
        status = CheckStatus.ERROR
        category = CiFailureCategory.DOCKER_FAILURE
        reason = (
            f"the sandbox failed while running '{check.name}' ({err.category.value}): {err.message}"
        )
    return CheckResult(
        **base,
        status=status,
        ended_at=datetime.now(UTC),
        duration_seconds=elapsed,
        failure_category=category,
        failure_reason=reason,
    )


def _from_sandbox(base: dict[str, Any], check: CheckConfig, sandbox: SandboxResult) -> CheckResult:
    status = CheckStatus.PASSED
    category: CiFailureCategory | None = None
    reason: str | None = None
    if sandbox.status is SandboxStatus.TIMED_OUT:
        status = CheckStatus.TIMED_OUT
        category = CiFailureCategory.TIMEOUT
        reason = f"'{check.name}' did not finish within {check.timeout_seconds}s and was killed"
    elif sandbox.status is SandboxStatus.OOM_KILLED:
        status = CheckStatus.FAILED
        category = CiFailureCategory.RESOURCE_LIMIT
        reason = f"'{check.name}' was killed: it ran out of memory"
    elif sandbox.status is SandboxStatus.DISK_LIMIT_EXCEEDED:
        status = CheckStatus.FAILED
        category = CiFailureCategory.RESOURCE_LIMIT
        reason = f"'{check.name}' was killed: it exceeded the workspace size limit"
    elif sandbox.status is SandboxStatus.FAILED:
        status = CheckStatus.FAILED
        category = FAILED_CATEGORY_BY_KIND[check.resolved_kind]
        code = (
            "an unknown status" if sandbox.exit_code is None else f"exit code {sandbox.exit_code}"
        )
        reason = f"'{check.name}' failed with {code}"
    return CheckResult(
        **base,
        status=status,
        exit_code=sandbox.exit_code,
        ended_at=sandbox.completed_at,
        duration_seconds=sandbox.duration_seconds,
        stdout=default_redactor.redact(sandbox.stdout),
        stderr=default_redactor.redact(sandbox.stderr),
        stdout_truncated=sandbox.stdout_truncated,
        stderr_truncated=sandbox.stderr_truncated,
        failure_category=category,
        failure_reason=reason,
    )


def _skipped(check: CheckConfig, reason: str) -> CheckResult:
    return CheckResult(**_identity(check), status=CheckStatus.SKIPPED, failure_reason=reason)


def _stop_reason(config: ValidationConfig, check: CheckConfig, result: CheckResult) -> str | None:
    """Why the remaining checks must be skipped after ``result`` (None: carry on)."""
    if result.status is CheckStatus.ERROR:
        # The sandbox itself is broken; every later check would hit the same wall.
        return f"skipped: the sandbox failed while running '{check.name}'"
    if not result.passed and config.stops_on_failure(check):
        return f"skipped: stop_on_failure after '{check.name}' {result.status.value}"
    return None


def _run_status(results: list[CheckResult]) -> RunStatus:
    if any(r.status is CheckStatus.ERROR for r in results):
        return RunStatus.ERROR
    if any(r.required and not r.passed for r in results):
        return RunStatus.FAILED
    return RunStatus.PASSED
