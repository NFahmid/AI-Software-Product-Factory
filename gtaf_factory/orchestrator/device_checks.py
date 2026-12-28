"""The CI step's ``device-tests`` host check, built per workflow from the repository's config."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from pathlib import Path

from gtaf_factory.database.models.artefact import Artefact
from gtaf_factory.device_testing.check import device_tests_check
from gtaf_factory.orchestrator.ui_check.service import HostCheck
from gtaf_factory.validation_engine.config import DeviceTestsConfig


def device_test_checks_for_workflows(
    *,
    config_for: Callable[[Artefact], DeviceTestsConfig | None],
    default_backend: str | None,
    artifacts_dir: Path,
) -> Callable[[uuid.UUID, Artefact], list[HostCheck]]:
    """``host_checks_for`` for on-device tests: one check when the repository configures them.

    Artefacts are kept under ``artifacts_dir/<workflow id>/`` so one workflow's screenshots
    survive the CI checkout being removed.
    """

    def host_checks(workflow_id: uuid.UUID, run: Artefact) -> list[HostCheck]:
        config = config_for(run)
        if config is None:
            return []
        return [
            device_tests_check(
                config,
                artifacts_dir=artifacts_dir / str(workflow_id),
                default_backend=default_backend,
            )
        ]

    return host_checks
