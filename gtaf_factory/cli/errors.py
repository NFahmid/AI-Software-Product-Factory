"""Turning a failure into one friendly line plus the factory's own failure category.

The category names are the ones the rest of the system already uses (the retry-policy and API
vocabularies: ``SCHEMA_VALIDATION``, ``LLM_API_ERROR``, ``INVALID_WORKFLOW_STATE`` ...). Details are
scrubbed of anything token-shaped and shown only on request; a traceback is shown only with
``--debug``.
"""

from __future__ import annotations

import traceback
from dataclasses import dataclass

from sqlalchemy.exc import OperationalError, PendingRollbackError

from gtaf_factory.engineering.delivery import DeliveryConfigError
from gtaf_factory.factory_common.redaction import scrub
from gtaf_factory.factory_common.secret_store import SecretStoreError
from gtaf_factory.integrations.gitlab.errors import GitLabIntegrationError
from gtaf_factory.integrations.llm.exceptions import LLMProviderError
from gtaf_factory.orchestrator.agent_executions.llm_retry import llm_failure_category
from gtaf_factory.orchestrator.config_check import ConfigurationInvalid
from gtaf_factory.orchestrator.design.exceptions import (
    DesignGenerationFailedError,
    DesignReadinessCheckFailedError,
    DesignWorkflowError,
)
from gtaf_factory.orchestrator.pm.exceptions import (
    InvalidWorkflowStateError,
    PMGenerationFailedError,
)
from gtaf_factory.orchestrator.repo_connections.service import RepoConnectionError
from gtaf_factory.orchestrator.repo_profile.service import RepoOnboardingFailedError
from gtaf_factory.orchestrator.workflows.exceptions import (
    InvalidWorkflowOperationError,
    WorkflowNotFoundError,
)
from gtaf_factory.policy_engine import PolicyError


@dataclass(frozen=True)
class FriendlyError:
    headline: str  # one line, what happened
    category: str  # the factory's failure category
    details: str  # scrubbed; shown on request
    hint: str | None = None


def classify(exc: BaseException) -> tuple[str, str, str | None]:
    """``(headline, category, hint)`` for an exception."""
    if isinstance(exc, PMGenerationFailedError):
        if getattr(exc, "paused", False):
            return (
                "The Product Manager agent could not reach the model provider.",
                exc.category,
                "A temporary problem: the workflow is paused, not failed. Resume it to try again.",
            )
        return (
            "The Product Manager agent could not produce valid output.",
            exc.category,
            "The workflow was marked FAILED; its attempts are in the audit log.",
        )
    if isinstance(exc, DesignGenerationFailedError):
        if getattr(exc, "paused", False):
            return (
                "The Design agent could not reach the model provider.",
                str(getattr(exc, "category", "LLM_API_ERROR")),
                "A temporary problem: the workflow is paused, not failed. Resume it to try again.",
            )
        return (
            "The Design agent could not produce a valid design.",
            str(getattr(exc, "category", "SCHEMA_VALIDATION")),
            "The workflow was marked FAILED; its attempts are in the audit log.",
        )
    if isinstance(exc, DesignReadinessCheckFailedError):
        return (
            "The design did not pass the readiness check.",
            "INVALID_WORKFLOW_STATE",
            "The workflow stays at DESIGN_COMPLETE.",
        )
    if isinstance(exc, LLMProviderError):
        return (
            "The language model provider failed.",
            llm_failure_category(exc),
            "Check OPENROUTER_API_KEY and your connection, then resume the workflow.",
        )
    if isinstance(exc, ConfigurationInvalid):
        return (
            "The configuration is not valid for this step.",
            "INVALID_INPUT",
            "Fix the settings named in the details (.env), then try again.",
        )
    if isinstance(exc, DeliveryConfigError):
        return (
            "The delivery half cannot run with this configuration.",
            "INVALID_INPUT",
            "Put the target project on ENGINEERING_ALLOWED_PROJECTS (.env).",
        )
    if isinstance(exc, WorkflowNotFoundError):
        return "No such workflow.", "INVALID_INPUT", None
    if isinstance(exc, InvalidWorkflowOperationError | InvalidWorkflowStateError):
        return (
            "That is not possible in the workflow's current state.",
            "INVALID_WORKFLOW_STATE",
            None,
        )
    if isinstance(exc, DesignWorkflowError):
        return (
            "That is not possible in the workflow's current state.",
            "INVALID_WORKFLOW_STATE",
            None,
        )
    if isinstance(exc, PolicyError):
        return "The policy refused this.", "POLICY_VIOLATION", None
    if isinstance(exc, RepoOnboardingFailedError):
        return (
            "The repository could not be analysed, so no agent was run on it.",
            exc.category,
            "The workflow was marked FAILED; the REPO_PROFILE_FAILED audit event says why. Fix "
            "the cause (access, branch, model) and start a new workflow.",
        )
    if isinstance(exc, RepoConnectionError):
        return (
            "The repository connection cannot be used.",
            "INVALID_INPUT",
            "Settings → Repositories: enter its tokens again or pick another repository.",
        )
    if isinstance(exc, SecretStoreError):
        return (
            "The operating system's credential store could not be used.",
            "UNKNOWN",
            "Unlock it (or enter the tokens again for this session only).",
        )
    if isinstance(exc, GitLabIntegrationError):
        return (
            "GitLab refused the request.",
            "GITLAB_ERROR",
            "Check the project path, the base branch and the tokens' access levels.",
        )
    if isinstance(exc, PendingRollbackError):
        # The connection dropped in the middle of a unit of work (Docker or the database stopped
        # while a long step, such as the coding agent, was running); every later statement of that
        # session fails with this error instead of the real one.
        return (
            "The database connection was lost while the workflow was running.",
            "UNKNOWN",
            "Start Docker Desktop and the database (`docker start gtaf-postgres`), restart "
            "`factory`, then resume the workflow. If it says the run is still in progress, "
            "answer that it is dead.",
        )
    if isinstance(exc, OperationalError):
        return (
            "The database is not reachable.",
            "UNKNOWN",
            "Start it with `docker compose up -d` and check DATABASE_URL.",
        )
    return f"Something went wrong ({type(exc).__name__}).", "UNKNOWN", None


def describe_error(exc: BaseException, *, debug: bool = False) -> FriendlyError:
    headline, category, hint = classify(exc)
    details = scrub(f"{type(exc).__name__}: {exc}")
    if debug:
        details += "\n\n" + scrub("".join(traceback.format_exception(exc)))
    return FriendlyError(headline=headline, category=category, details=details, hint=hint)
