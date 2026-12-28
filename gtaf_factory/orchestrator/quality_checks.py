"""The factory's own deterministic host checks, built per workflow for the CI step.

Each check reads the checkout CI validated (and ``git``), never a model or the network; its mode
(off, advisory, blocking) is a gate in ``policies/quality_gates.yaml``. The CI step runs the checks
this module returns after the sandbox checks, next to the UI consistency check.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from pathlib import Path

from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.orchestrator.request_text import request_text
from gtaf_factory.orchestrator.ui_check.service import HostCheck, engineering_base
from gtaf_factory.sandbox.errors import SandboxError
from gtaf_factory.sandbox.models import SandboxSpec
from gtaf_factory.sandbox.policies import NetworkMode
from gtaf_factory.validation_engine.checks.access_probe import (
    PROBE_TIMEOUT_SECONDS,
    access_probe_check,
)
from gtaf_factory.validation_engine.checks.fastapi_access import fastapi_access_check
from gtaf_factory.validation_engine.checks.helper_bypass import helper_bypass_check
from gtaf_factory.validation_engine.runner import SandboxRunner

logger = get_logger(__name__)


def sandbox_command(
    runner: SandboxRunner | None, image: str | None, workflow_id: uuid.UUID
) -> Callable[[list[str], Path], tuple[int | None, str]] | None:
    """A way to run one command in the checkout's sandbox (no network, ``.git`` read-only)."""
    if runner is None:
        return None

    def run(argv: list[str], workspace: Path) -> tuple[int | None, str]:
        spec = SandboxSpec(
            workflow_id=str(workflow_id),
            run_id=f"probe-{uuid.uuid4().hex[:8]}",
            workspace_path=workspace,
            command=argv,
            image=image,
            timeout_seconds=PROBE_TIMEOUT_SECONDS,
            network_mode=NetworkMode.NONE,
            git_read_only=True,
        )
        try:
            result = runner.run(spec, context="validation")
        except SandboxError as err:
            return None, f"sandbox error: {err.message}"
        return result.exit_code, result.stdout

    return run


def quality_host_checks_for_workflows(
    db: Session,
    *,
    runner: SandboxRunner | None = None,
    image: str | None = None,
) -> Callable[[uuid.UUID, Artefact], list[HostCheck]]:
    """The CI step's ``host_checks_for`` for the factory's own checks (see the module docstring).

    ``runner`` and ``image`` let a check run the project's own code in the sandbox (the access
    probe); without a runner those checks are left out.
    """

    def host_checks(workflow_id: uuid.UUID, run: Artefact) -> list[HostCheck]:
        base_branch, candidates = engineering_base(run)
        checks: list[HostCheck] = []
        bypass = helper_bypass_check(
            base_branch=base_branch,
            base_candidates=candidates,
            story_text=request_text(db, workflow_id),
        )
        if bypass is not None:
            checks.append(bypass)
        probe = access_probe_check(
            run_in_sandbox=sandbox_command(runner, image, workflow_id),
            base_branch=base_branch,
            base_candidates=candidates,
        )
        if probe is not None:
            checks.append(probe)
        routes = fastapi_access_check(base_branch=base_branch, base_candidates=candidates)
        if routes is not None:
            checks.append(routes)
        return checks

    return host_checks


__all__ = ["quality_host_checks_for_workflows", "request_text"]
