"""Builds the configured ``CodingHarness`` from application settings.

The only module outside ``integrations/opencode/`` allowed to import the OpenCode
adapter (enforced by tests/agents/engineer/test_architecture.py), so the agent and
orchestrator never branch on harness name. Switching harness is a one-line change:
``CODING_HARNESS=fake|opencode``.
"""

from __future__ import annotations

from typing import Any

from gtaf_factory.agents.engineer.harness import CodingHarness
from gtaf_factory.database.config import Settings
from gtaf_factory.database.config import settings as default_settings

SUPPORTED_HARNESSES = ("opencode", "fake")
SUPPORTED_EXECUTORS = ("docker", "host")


class UnsupportedCodingHarnessError(Exception):
    """Raised when ``settings.coding_harness`` names a harness with no implementation."""

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(
            f"Unknown CODING_HARNESS '{name}'; supported values: {', '.join(SUPPORTED_HARNESSES)}."
        )


class UnsupportedCodingExecutorError(Exception):
    """``CODING_EXECUTOR`` is unknown, or ``docker`` was chosen without a sandbox runner."""


def get_harness(
    config: Settings = default_settings,
    *,
    runner: Any = None,
    sandbox_image: str | None = None,
) -> CodingHarness:
    """Construct the ``CodingHarness`` named by ``config.coding_harness``.

    ``runner`` (a ``sandbox.DockerRunner``) is required for ``CODING_EXECUTOR=docker``: the
    factory never falls back to running the coding tool on the host by itself.
    """
    name = config.coding_harness.strip().lower()
    if name == "fake":
        from gtaf_factory.agents.engineer.testing import FakeCodingHarness

        return FakeCodingHarness()
    if name == "opencode":
        # Imported lazily so selecting another harness never loads OpenCode code.
        from gtaf_factory.integrations.opencode import OpenCodeHarness

        executor = config.coding_executor.strip().lower()
        if executor == "host":
            return OpenCodeHarness()
        if executor == "docker":
            if runner is None:
                raise UnsupportedCodingExecutorError(
                    "CODING_EXECUTOR=docker needs a sandbox runner; pass runner=DockerRunner(...) "
                    "or set CODING_EXECUTOR=host for debugging"
                )
            from gtaf_factory.integrations.opencode.runtime import SandboxRuntime

            # The key comes from the application settings (.env), not only the process
            # environment; it is the only credential handed to the container.
            key = config.openrouter_api_key.get_secret_value()
            environ = {"OPENROUTER_API_KEY": key} if key else None
            return OpenCodeHarness(
                runtime=SandboxRuntime(
                    runner,
                    image=sandbox_image,
                    environ=environ,
                    memory=config.opencode_sandbox_memory.strip() or None,
                )
            )
        raise UnsupportedCodingExecutorError(
            f"Unknown CODING_EXECUTOR '{config.coding_executor}'; "
            f"supported values: {', '.join(SUPPORTED_EXECUTORS)}."
        )
    raise UnsupportedCodingHarnessError(config.coding_harness)
