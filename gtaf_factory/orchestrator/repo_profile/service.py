"""Repo profile step: describe the target repository once per commit, before the PM Agent runs.

``RepoProfileService.ensure_profile`` finds the base branch's current commit SHA (a read-only API
call, no clone), looks for a profile already built for that exact commit, and only on a miss makes a
shallow read-only clone, collects facts, asks the language model for the analysis, checks it against
the files and caches it. A workflow that targets a commit someone already profiled costs nothing.

Properties that matter:

* **Read-only.** Only ``verify_repository``, ``get_remote_ref_sha`` and ``clone_repository`` are
  used (the read credential does the cloning). No branch is created, nothing is committed or
  pushed, and the clone is deleted when the step ends. Existing branches are never touched.
* **``ensure_profile`` is advisory, ``onboard`` is the gate.** ``ensure_profile`` records a failure
  and returns ``None``. ``onboard`` (what the PM node calls) requires a profile: without one the
  workflow is moved to FAILED and ``RepoOnboardingFailedError`` is raised, so no agent ever works
  on a repository it has not understood. A revision whose re-profiling fails keeps the profile
  already pinned instead.
* **Pinned.** ``onboard`` records the profile on the workflow (``Workflow.repo_profile_id``); every
  later agent (Design, Engineer, Reviewer) is given that same snapshot (``pinned``).
* **Cheap on a new commit.** The analysis is keyed by a hash of everything the model was shown
  (``input_hash``); a commit that does not change that material reuses the analysis without a
  model call (the facts are always collected again).
* **Audited.** Every outcome writes a ``REPO_PROFILE_*`` event with the project, branch, commit
  SHA and the schema and prompt versions, so it is always possible to say which profile a run saw.
* **Generated, not authoritative.** The content is labelled as generated and its feature evidence
  is checked against the files; where the profile and the files disagree, the files win.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import shlex
import time
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from gtaf_factory.agents.environment.agent import AGENT_TYPE as ENVIRONMENT_AGENT_TYPE
from gtaf_factory.agents.environment.agent import EnvironmentAgent
from gtaf_factory.agents.environment.material import (
    build_material,
    folders_without_checks,
    tools_after_setup,
)
from gtaf_factory.agents.environment.parsing import EnvironmentParseError, parse_checks
from gtaf_factory.agents.repo_profile.agent import (
    AGENT_TYPE,
    RepoProfileAgent,
    RepoProfileAgentOutput,
    render_input,
)
from gtaf_factory.agents.repo_profile.facts import CollectedFacts, collect_facts
from gtaf_factory.agents.repo_profile.parsing import (
    RepoProfileParseError,
    parse_analysis,
    verify_against_files,
)
from gtaf_factory.database.config import Settings
from gtaf_factory.database.config import settings as default_settings
from gtaf_factory.database.models.agent_execution import AgentExecution
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.repo_profile import RepoProfile
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.factory_common.logging_setup import in_stage
from gtaf_factory.factory_common.progress import (
    ProgressSink,
    StepHandle,
    reported_step,
    short_reason,
)
from gtaf_factory.factory_common.redaction import get_logger, scrub
from gtaf_factory.integrations.gitlab.errors import GitLabIntegrationError
from gtaf_factory.integrations.gitlab.models import CloneResult, RepositoryVerification
from gtaf_factory.integrations.gitlab.workspace import Workspace, WorkspaceManager
from gtaf_factory.integrations.llm.exceptions import LLMProviderError
from gtaf_factory.integrations.llm.types import LLMResponse
from gtaf_factory.orchestrator.agent_executions.llm_retry import LLMCallOutcome, call_with_retry
from gtaf_factory.orchestrator.agent_executions.service import AgentExecutionService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.state_machine.audit import make_audit_listener
from gtaf_factory.orchestrator.state_machine.machine import WorkflowStateMachine
from gtaf_factory.orchestrator.validation_configs.service import ValidationConfigService
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.policy_engine.rules import COMMAND_NOT_ALLOWED
from gtaf_factory.schemas.repo_profile import (
    PROFILE_SCHEMA_VERSION,
    CommandHint,
    ProfileAnalysis,
    ProfileFacts,
    RepoProfileContent,
)
from gtaf_factory.schemas.stack import StackManifest
from gtaf_factory.stacks import get_registry
from gtaf_factory.stacks.plan import EnvironmentPlan, build_plan
from gtaf_factory.validation_engine.errors import ValidationConfigError
from gtaf_factory.validation_engine.stacks import lockfile_committed

logger = get_logger(__name__)
#: Rounds the Environment Agent gets (the second carries the reasons its commands were refused).
ENVIRONMENT_MAX_ATTEMPTS = 2

ACTOR_ID = "repo_profile"


def _plan_or_none(stack: StackManifest | None, registry: Any) -> EnvironmentPlan | None:
    """The environment plan, or None (an older profile, or a plan that cannot be built): the
    check list is then drafted the way it was before plans existed."""
    if stack is None:
        return None
    try:
        return build_plan(stack, registry)
    except Exception:  # noqa: BLE001 - the plan is an addition; onboarding must still go on
        logger.exception("the environment plan could not be built")
        return None


def _plan_gaps(
    plan: EnvironmentPlan | None, stack: StackManifest | None, registry: Any
) -> list[str]:
    """Languages of the projects the sandbox cannot run yet by the environment plan: a toolchain
    the registry does not have, or no image that carries every toolchain at the versions the
    repository asks for (one is composed, built and verified by stack onboarding)."""
    if plan is None or stack is None:
        return []
    from gtaf_factory.agents.repo_profile.facts import stack_languages

    known = getattr(registry, "toolchains", {})
    missing = {c.path for c in stack.components if c.toolchain not in known}
    if not missing and plan.exists:
        return []
    affected = (
        [c for c in stack.components if c.path in missing]
        if missing
        else [
            c
            for c in stack.components
            if c.toolchain in plan.toolchains or any(pin in plan.versions for pin in c.version_pins)
        ]
    )
    return stack_languages(
        StackManifest.model_validate(
            {
                "components": [c.model_dump() for c in affected],
                "toolchains": sorted({c.toolchain for c in affected}),
            }
        )
    ) or ["the repository's stack"]


class GitLabForProfile(Protocol):
    """The read-only part of ``GitLabService`` this step uses (and nothing that can write)."""

    def verify_repository(
        self, workflow_id: str, *, force_refresh: bool = False
    ) -> RepositoryVerification: ...
    def get_remote_ref_sha(self, workflow_id: str, ref: str) -> str: ...
    def clone_repository(
        self, workspace: Workspace, *, depth: int | None = None
    ) -> CloneResult: ...


@dataclass(frozen=True, slots=True)
class RepoProfileRef:
    """A profile a run used, with the facts needed to record which one it was."""

    profile_id: uuid.UUID
    project_path: str
    branch: str
    commit_sha: str
    schema_version: str
    prompt_version: str
    content: RepoProfileContent
    reused: bool

    def run_metadata(self) -> dict[str, Any]:
        """What an agent execution records about the profile it was given."""
        return {
            "profile_id": str(self.profile_id),
            "project_path": self.project_path,
            "branch": self.branch,
            "commit_sha": self.commit_sha,
            "schema_version": self.schema_version,
            "prompt_version": self.prompt_version,
        }


class RepoOnboardingFailedError(Exception):
    """The repository could not be understood, so the workflow was stopped (moved to FAILED)."""

    def __init__(self, category: str, message: str) -> None:
        self.category = category
        super().__init__(message)


class StackOnboardingRequired(RepoOnboardingFailedError):  # noqa: N818 - states what it is
    """The repository needs tech stacks the sandbox lacks, and a person can add them now.

    Raised instead of failing the workflow (which is left exactly as it was) when the session can
    take the question to a person (``RepoProfileService(stack_onboarding=True)``). A caller that
    cannot (the API) never sees it: there the workflow fails with ``UNSUPPORTED_STACK`` as before.
    Being a ``RepoOnboardingFailedError`` keeps every handler of that error working.
    """

    def __init__(self, project_path: str, languages: list[str]) -> None:
        super().__init__(
            "UNSUPPORTED_STACK",
            f"{project_path} needs {', '.join(languages)}, which the sandbox cannot build or "
            "test yet",
        )
        self.project_path = project_path
        self.languages = languages


class _Failure(Exception):
    def __init__(self, category: str, message: str) -> None:
        self.category = category
        super().__init__(message)


class _Skipped(Exception):
    """Nothing worth profiling (an empty repository)."""


class _Spent:
    """Tokens and cost of every attempt of one run, failed ones included."""

    def __init__(self) -> None:
        self.attempts = 0
        self.input_tokens: int | None = None
        self.output_tokens: int | None = None
        self.cost: Decimal | None = None

    def add(self, response: LLMResponse) -> None:
        self.attempts += 1
        if response.usage.input_tokens is not None:
            self.input_tokens = (self.input_tokens or 0) + response.usage.input_tokens
        if response.usage.output_tokens is not None:
            self.output_tokens = (self.output_tokens or 0) + response.usage.output_tokens
        if response.estimated_cost_usd is not None:
            self.cost = (self.cost or Decimal(0)) + Decimal(str(response.estimated_cost_usd))


def _day(moment: Any) -> str:
    """A stored profile's date for a step result (``unknown date`` when it has none)."""
    return moment.strftime("%Y-%m-%d") if moment is not None else "unknown date"


def _measured(collected: CollectedFacts) -> str:
    """What reading the files found, in one line for the step result."""
    facts = collected.facts
    languages = ", ".join(facts.languages) or "none detected"
    return (
        f"{len(collected.repository.file_tree)} paths in the file tree; languages: {languages}; "
        f"{len(facts.validation_commands)} validation command(s) found"
    )


def _category(exc: BaseException) -> str:
    if isinstance(exc, _Failure):
        return exc.category
    if isinstance(exc, GitLabIntegrationError):
        return "GITLAB_ERROR"
    return "UNEXPECTED"


class RepoProfileService:
    def __init__(
        self,
        db: Session,
        gitlab: GitLabForProfile,
        workspaces: WorkspaceManager,
        agent: RepoProfileAgent,
        config: Settings = default_settings,
        *,
        policy: PolicyEngine | None = None,
        sleep: Callable[[float], None] = time.sleep,
        stack_onboarding: bool = False,
        progress: ProgressSink | None = None,
        environment_agent: EnvironmentAgent | None = None,
    ) -> None:
        self._stack_onboarding = stack_onboarding
        #: Asked how to check the folders whose files do not say (None: they get no checks).
        self._environment_agent = environment_agent
        #: What a front-end shows while this runs (each step, the model call); observation only.
        self._progress = progress
        self._db = db
        self._gitlab = gitlab
        self._workspaces = workspaces
        self._agent = agent
        self._config = config
        self._policy = policy
        self._sleep = sleep
        self._executions = AgentExecutionService(db)
        self._audit = AuditService(db)
        #: ``(category, message)`` of the last failed ``ensure_profile`` (for ``onboard``).
        self.last_failure: tuple[str, str] | None = None

    @property
    def gitlab(self) -> GitLabForProfile:
        return self._gitlab

    @property
    def workspaces(self) -> WorkspaceManager:
        return self._workspaces

    # -- public ---------------------------------------------------------------------------

    @in_stage("repo_profile")
    def ensure_profile(self, workflow_id: uuid.UUID) -> RepoProfileRef | None:
        """The profile of the base branch's current commit, or ``None`` if it cannot be had.

        Never raises for a profiling problem: the caller carries on without a profile.
        """
        context: dict[str, Any] = {}
        self.last_failure = None
        try:
            wf = str(workflow_id)
            with self._step("Verifying read access to the repository on GitLab") as step:
                verification = self._gitlab.verify_repository(wf)
                project, branch = verification.path_with_namespace, verification.base_branch
                step.result = f"{project}, base branch '{branch}'"
            context = {"project_path": project, "branch": branch}
            with self._step(f"Reading the latest commit of '{branch}' on GitLab") as step:
                sha = self._gitlab.get_remote_ref_sha(wf, branch)
                step.result = sha[:8]
            context["commit_sha"] = sha
            with self._step(f"Looking for a stored profile of {project} at {sha[:8]}") as step:
                cached = self._find(project, branch, sha)
                step.result = (
                    f"found profile {str(cached.profile_id)[:8]} from {_day(cached.created_at)}: "
                    "reusing it, no model call"
                    if cached is not None
                    else "none stored: a new profile has to be made"
                )
            if cached is not None:
                return self._reuse(workflow_id, cached)
            return self._generate(workflow_id, project, branch, sha)
        except _Skipped as exc:
            self.last_failure = ("EMPTY_REPOSITORY", str(exc))
            self._record(
                workflow_id, AuditEventType.REPO_PROFILE_SKIPPED, reason=str(exc), **context
            )
            return None
        except Exception as exc:  # advisory step: any failure is recorded, never propagated
            category = _category(exc)
            error = scrub(str(exc))
            logger.warning("repo profile failed (%s): %s", category, error)
            self.last_failure = (category, error)
            self._record(
                workflow_id,
                AuditEventType.REPO_PROFILE_FAILED,
                category=category,
                error=error,
                **context,
            )
            return None

    # -- cache ----------------------------------------------------------------------------

    def _find(self, project: str, branch: str, sha: str) -> RepoProfile | None:
        return self._db.scalars(
            select(RepoProfile).where(
                RepoProfile.project_path == project,
                RepoProfile.branch == branch,
                RepoProfile.commit_sha == sha,
                RepoProfile.schema_version == PROFILE_SCHEMA_VERSION,
                RepoProfile.prompt_version == self._agent.prompt_version,
            )
        ).first()

    def _ref(self, row: RepoProfile, *, reused: bool) -> RepoProfileRef:
        return RepoProfileRef(
            profile_id=row.profile_id,
            project_path=row.project_path,
            branch=row.branch,
            commit_sha=row.commit_sha,
            schema_version=row.schema_version,
            prompt_version=row.prompt_version,
            content=RepoProfileContent.model_validate(row.content),
            reused=reused,
        )

    def _reuse(self, workflow_id: uuid.UUID, row: RepoProfile) -> RepoProfileRef:
        ref = self._ref(row, reused=True)
        self._record(workflow_id, AuditEventType.REPO_PROFILE_REUSED, **ref.run_metadata())
        return ref

    # -- generation -----------------------------------------------------------------------

    def _generate(
        self, workflow_id: uuid.UUID, project: str, branch: str, expected_sha: str
    ) -> RepoProfileRef:
        with self._workspaces.create(str(workflow_id), f"profile-{uuid.uuid4().hex[:12]}") as ws:
            with self._step(
                f"Cloning {project} (branch '{branch}', latest commit only) into a temporary folder"
            ) as step:
                clone = self._gitlab.clone_repository(ws, depth=1)
                step.result = f"commit {clone.base_commit_sha[:8]}"
            # Key the profile under what was actually analysed: the branch may have moved since
            # the SHA lookup, and the cache must never hold content under a commit it is not from.
            sha = clone.base_commit_sha
            if sha != expected_sha:
                cached = self._find(project, branch, sha)
                if cached is not None:
                    return self._reuse(workflow_id, cached)
            with self._step(
                "Measuring the repository (languages, commands, data fields, screens, "
                "design tokens)"
            ) as step:
                collected = collect_facts(clone.repo_path)
                step.result = _measured(collected)
            if not collected.repository.file_tree and not collected.facts.marker_files:
                raise _Skipped("the repository has no files to profile")
            collected = self._fill_check_gaps(workflow_id, collected, clone.repo_path)
            return self._analyse_and_store(
                workflow_id, project, branch, sha, collected, clone.repo_path
            )

    def _fill_check_gaps(
        self, workflow_id: uuid.UUID, collected: CollectedFacts, root: Path
    ) -> CollectedFacts:
        """Ask the Environment Agent for the checks of the folders that have a project and no
        test command the repository's own files name. Its commands pass the same rules as the
        ones read from the files; nothing it says is needed for the profile, so a failure leaves
        the facts as they were."""
        agent = self._environment_agent
        facts = collected.facts
        needing = folders_without_checks(facts, root)
        if agent is None or not needing:
            return collected
        shown = ", ".join(f"{d}/" if d != "." else "the root" for d in needing)
        with self._step(
            f"Asking the Environment Agent how to test {shown} (the repository does not say)"
        ) as step:
            hints = self._ask_environment(workflow_id, agent, root, facts, needing)
            step.result = (
                f"{len(hints)} check(s): "
                + "; ".join(f"{h.directory}: {h.command}" for h in hints[:4])
                if hints
                else "none it could justify; those folders get no checks"
            )
        if not hints:
            return collected
        updated = facts.model_copy(
            update={"validation_commands": [*facts.validation_commands, *hints]}
        )
        return dataclasses.replace(collected, facts=updated)

    def _ask_environment(
        self,
        workflow_id: uuid.UUID,
        agent: EnvironmentAgent,
        root: Path,
        facts: ProfileFacts,
        needing: list[str],
    ) -> list[CommandHint]:
        material = build_material(root, facts, needing)
        policy = self._policy
        validation = policy.security.commands.contexts.get("validation") if policy else None
        tools = sorted(validation.allowed_executables) if validation is not None else []
        # Build tools of the repository's own stack that the sandbox does not have yet (mvn for a
        # Maven project before its toolchain is set up). The stack is set up before any check
        # runs, so they are the right answer; the command policy checks them again then.
        pending = tools_after_setup(facts, tools)
        if pending:
            material["tools_after_setup"] = pending

        def allowed(command: str) -> bool:
            if policy is None:
                return True
            try:
                parts = shlex.split(command)
                verdict = policy.evaluate_command(parts, context="validation")
            except ValueError:
                return False
            if verdict.allowed:
                return True
            return verdict.rule_id == COMMAND_NOT_ALLOWED and bool(parts) and parts[0] in pending

        execution = self._executions.start(
            workflow_id=workflow_id,
            agent_type=ENVIRONMENT_AGENT_TYPE,
            model=self._config.llm_model,
            provider=self._config.llm_provider,
            run_metadata={"purpose": "check commands", "folders": needing},
        )
        tokens_in = tokens_out = 0
        cost: float | None = None
        feedback = previous = None
        hints: list[CommandHint] = []
        try:
            for attempt in range(1, ENVIRONMENT_MAX_ATTEMPTS + 1):
                out = agent.propose(
                    material,
                    tools,
                    model=self._config.llm_model,
                    correction_feedback=feedback,
                    previous_response=previous,
                )
                tokens_in += out.response.usage.input_tokens or 0
                tokens_out += out.response.usage.output_tokens or 0
                if out.response.estimated_cost_usd is not None:
                    cost = (cost or 0.0) + out.response.estimated_cost_usd
                try:
                    parsed = parse_checks(
                        out.raw_content,
                        root,
                        needing=needing,
                        existing=facts.validation_commands,
                        allowed=allowed,
                    )
                except EnvironmentParseError as exc:
                    feedback, previous = str(exc), out.raw_content
                    self._executions.record_retry(execution, attempt=attempt, reason=feedback)
                    continue
                hints = parsed.hints
                if not parsed.refused or attempt == ENVIRONMENT_MAX_ATTEMPTS:
                    break
                feedback, previous = "\n".join(parsed.refused[:12]), out.raw_content
                self._executions.record_retry(execution, attempt=attempt, reason=feedback)
        except Exception as exc:  # noqa: BLE001 - the profile does not depend on this answer
            logger.warning("environment agent failed: %s", exc)
            self._executions.fail(
                execution,
                error_message=str(exc)[:500],
                category=_category(exc),
                input_tokens=tokens_in,
                output_tokens=tokens_out,
                estimated_cost=Decimal(str(cost)) if cost is not None else None,
                details={"stage": "environment"},
            )
            return []
        self._executions.complete(
            execution,
            input_tokens=tokens_in,
            output_tokens=tokens_out,
            estimated_cost=Decimal(str(cost)) if cost is not None else None,
        )
        return hints

    def _analyse_and_store(
        self,
        workflow_id: uuid.UUID,
        project: str,
        branch: str,
        sha: str,
        collected: CollectedFacts,
        repo_path: Path,
    ) -> RepoProfileRef:
        # The commit is left out of the hash: what matters is what the model would read.
        input_hash = hashlib.sha256(
            (
                self._agent.prompt_version + "\n" + render_input(project, branch, "", collected)
            ).encode("utf-8")
        ).hexdigest()
        with self._step(
            "Checking whether a profile built from identical input already exists"
        ) as step:
            earlier = self._by_input(project, input_hash)
            step.result = (
                f"yes, profile {str(earlier.profile_id)[:8]}: its analysis is reused, no model call"
                if earlier is not None
                else "no: the model has to analyse this repository"
            )
        if earlier is not None:
            return self._carry_forward(workflow_id, earlier, sha, collected, repo_path, input_hash)
        execution = self._executions.start(
            workflow_id=workflow_id,
            agent_type=AGENT_TYPE,
            model=self._config.llm_model,
            provider=self._config.llm_provider,
            run_metadata={"purpose": "profile", "commit_sha": sha},
        )
        spent = _Spent()
        try:
            analysis, output = self._ask(execution, project, branch, sha, collected, spent)
            with self._step("Checking the model's claims against the files in the clone") as step:
                analysis = verify_against_files(analysis, repo_path, collected.facts.style)
                unproven = sum(1 for f in analysis.features if f.unverified)
                step.result = (
                    f"{len(analysis.features)} features, {unproven} without evidence in the files"
                )
            content = RepoProfileContent(
                project_path=project,
                branch=branch,
                commit_sha=sha,
                facts=collected.facts,
                analysis=analysis,
            )
            with self._step("Saving the profile") as step:
                row = self._store(workflow_id, content, output, input_hash=input_hash)
                step.result = f"profile {str(row.profile_id)[:8]}"
        except Exception as exc:
            self._executions.fail(
                execution,
                error_message=f"{_category(exc)}: {exc}",
                category=_category(exc),
                attempts=spent.attempts,
                input_tokens=spent.input_tokens,
                output_tokens=spent.output_tokens,
                estimated_cost=spent.cost,
                details={"stage": "repo_profile"},
            )
            raise
        self._executions.complete(
            execution,
            input_tokens=spent.input_tokens,
            output_tokens=spent.output_tokens,
            estimated_cost=spent.cost,
        )
        ref = self._ref(row, reused=False)
        design = content.analysis.design_system
        self._record(
            workflow_id,
            AuditEventType.REPO_PROFILE_GENERATED,
            execution_id=str(execution.execution_id),
            features=len(content.analysis.features),
            unverified_features=sum(1 for f in content.analysis.features if f.unverified),
            design_tokens=len(design.tokens) if design else 0,
            unverified_design_tokens=sum(1 for t in design.tokens if t.unverified) if design else 0,
            ui_components=len(design.components) if design else 0,
            **ref.run_metadata(),
        )
        return ref

    def _ask(
        self,
        execution: AgentExecution,
        project: str,
        branch: str,
        sha: str,
        collected: CollectedFacts,
        spent: _Spent,
    ) -> tuple[ProfileAnalysis, RepoProfileAgentOutput]:
        """The bounded generate-parse loop (the same shape as the PM Agent's)."""
        max_attempts = self._config.repo_profile_max_validation_retries + 1
        feedback: str | None = None
        previous: str | None = None
        for attempt in range(1, max_attempts + 1):
            outcome = LLMCallOutcome()
            try:
                output = call_with_retry(
                    partial(
                        self._agent.generate,
                        project,
                        branch,
                        sha,
                        collected,
                        correction_feedback=feedback,
                        previous_response=previous,
                        **self._begin_attempt(attempt, max_attempts),
                    ),
                    executions=self._executions,
                    execution=execution,
                    outcome=outcome,
                    policy=self._policy,
                    sleep=self._sleep,
                )
            except LLMProviderError as exc:
                raise _Failure(
                    outcome.category or "LLM_API_ERROR", f"provider call failed: {exc}"
                ) from exc
            spent.add(output.response)
            previous = output.raw_content
            try:
                return parse_analysis(output.raw_content), output
            except RepoProfileParseError as exc:
                feedback = str(exc)
                if self._progress is not None:
                    self._progress.attempt_failed(
                        "repo_profile", attempt, max_attempts, short_reason(feedback)
                    )
                if attempt < max_attempts:
                    self._executions.record_retry(execution, attempt=attempt, reason=feedback)
        raise _Failure(
            "SCHEMA_VALIDATION",
            f"no valid profile after {max_attempts} attempt(s): {feedback}",
        )

    def _begin_attempt(self, attempt: int, max_attempts: int) -> dict[str, Any]:
        """Tell the front-end a model call starts, and hand the agent its streaming callbacks."""
        if self._progress is None:
            return {}
        self._progress.attempt_started(
            "repo_profile", attempt, max_attempts, self._config.llm_model
        )
        return {"on_token": self._progress.token, "on_thinking": self._progress.thinking}

    def _step(self, text: str) -> AbstractContextManager[StepHandle]:
        """Report one step of understanding the repository (see ``gtaf_factory.factory_common.progress``)."""
        return reported_step(self._progress, "repo_profile", text)

    def _store(
        self,
        workflow_id: uuid.UUID,
        content: RepoProfileContent,
        output: RepoProfileAgentOutput | None,
        *,
        input_hash: str | None = None,
        prompt_version: str | None = None,
        model: str | None = None,
        provider: str | None = None,
    ) -> RepoProfile:
        payload = content.model_dump(mode="json")
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        row = RepoProfile(
            project_path=content.project_path,
            branch=content.branch,
            commit_sha=content.commit_sha,
            schema_version=content.schema_version,
            prompt_version=output.prompt_version if output else (prompt_version or ""),
            content=payload,
            content_hash=digest,
            input_hash=input_hash,
            model=output.model if output else model,
            provider=output.provider if output else provider,
            created_by_workflow_id=workflow_id,
        )
        savepoint = self._db.begin_nested()
        try:
            self._db.add(row)
            self._db.flush()
            savepoint.commit()
        except IntegrityError:
            # Another process profiled the same commit first: use theirs.
            savepoint.rollback()
            existing = self._find(content.project_path, content.branch, content.commit_sha)
            if existing is None:
                raise
            return existing
        return row

    def _by_input(self, project: str, input_hash: str) -> RepoProfile | None:
        return self._db.scalars(
            select(RepoProfile)
            .where(
                RepoProfile.project_path == project,
                RepoProfile.input_hash == input_hash,
                RepoProfile.schema_version == PROFILE_SCHEMA_VERSION,
                RepoProfile.prompt_version == self._agent.prompt_version,
            )
            .order_by(RepoProfile.created_at.desc())
        ).first()

    def _carry_forward(
        self,
        workflow_id: uuid.UUID,
        earlier: RepoProfile,
        sha: str,
        collected: CollectedFacts,
        repo_path: Path,
        input_hash: str,
    ) -> RepoProfileRef:
        """A new commit whose relevant material is unchanged: reuse the analysis, no model call.

        The facts are this commit's; the analysis is checked against this commit's files again.
        """
        previous = RepoProfileContent.model_validate(earlier.content)
        content = RepoProfileContent(
            project_path=earlier.project_path,
            branch=earlier.branch,
            commit_sha=sha,
            facts=collected.facts,
            analysis=verify_against_files(previous.analysis, repo_path, collected.facts.style),
        )
        row = self._store(
            workflow_id,
            content,
            None,
            input_hash=input_hash,
            prompt_version=earlier.prompt_version,
            model=earlier.model,
            provider=earlier.provider,
        )
        ref = self._ref(row, reused=True)
        self._record(
            workflow_id,
            AuditEventType.REPO_PROFILE_GENERATED,
            analysis_reused_from=str(earlier.profile_id),
            **ref.run_metadata(),
        )
        return ref

    # -- the gate -------------------------------------------------------------------------

    def pinned(self, workflow_id: uuid.UUID) -> RepoProfileRef | None:
        """The profile pinned to ``workflow_id`` (what every agent of it is given)."""
        workflow = self._db.get(Workflow, workflow_id)
        if workflow is None or workflow.repo_profile_id is None:
            return None
        row = self._db.get(RepoProfile, workflow.repo_profile_id)
        return None if row is None else self._ref(row, reused=True)

    def onboard(self, workflow_id: uuid.UUID) -> RepoProfileRef:
        """Understand the repository before any agent works on it, or stop the workflow.

        Returns the pinned profile. A first run without a profile, or a repository whose stack the
        sandbox cannot build, moves the workflow to FAILED and raises
        ``RepoOnboardingFailedError``.
        """
        already = self.pinned(workflow_id)
        ref = self.ensure_profile(workflow_id)
        if ref is None:
            if already is not None:
                # A revision: the repository could not be read again; keep what was understood.
                return already
            category, message = self.last_failure or ("UNKNOWN", "the repository could not be read")
            self._fail(workflow_id, category, f"repository onboarding failed: {message}")
        assert ref is not None
        facts = ref.content.facts
        # Asked of the registry now, not read from the stored profile: a stack added since the
        # profile was made (this session, after a person approved it) must count.
        registry = get_registry()
        supported = registry.languages()
        unverified = self._unverified_languages(ref.project_path, registry)
        unsupported = [
            lang for lang in facts.languages if lang not in supported or lang in unverified
        ]
        plan = _plan_or_none(facts.stack, registry)
        for lang in _plan_gaps(plan, facts.stack, registry):
            if lang not in unsupported:
                unsupported.append(lang)
        found = ", ".join(facts.languages)
        with self._step(
            f"Checking that the sandbox can build and test {found or 'this repository'}"
        ) as step:
            if unsupported:
                waiting = [lang for lang in unsupported if lang in unverified]
                step.result = f"not supported yet: {', '.join(unsupported)}" + (
                    f" (set up, but the stack has not passed its check in the sandbox: "
                    f"{', '.join(waiting)})"
                    if waiting
                    else ""
                )
            elif facts.languages:
                step.result = f"supported: {found}"
            else:
                step.result = "no programming language was detected"
            if self._stack_onboarding and unsupported:
                raise StackOnboardingRequired(ref.project_path, unsupported)
            if facts.languages and set(facts.languages) <= set(unsupported):
                self._fail(
                    workflow_id,
                    "UNSUPPORTED_STACK",
                    f"{ref.project_path} is {', '.join(facts.languages)}, which the sandbox cannot "
                    "build or test yet",
                )
        self._pin(workflow_id, ref, already)
        # Imported here: ``gtaf_factory.orchestrator.engineer`` imports this package (the assembler reads the
        # pinned profile), so a module-level import would be circular.
        from gtaf_factory.orchestrator.engineer.run_models import EngineeringSettings

        with self._step(
            f"Drafting the CI check list for {ref.project_path} from "
            f"{len(facts.validation_commands)} command(s) found in the repository"
        ) as step:
            try:
                draft = ValidationConfigService(self._db).ensure_draft(
                    ref.project_path,
                    list(facts.validation_commands),
                    workflow_id=workflow_id,
                    profile_id=ref.profile_id,
                    lockfile=lockfile_committed(
                        (h.command for h in facts.validation_commands), facts.layout
                    ),
                    lockfiles=facts.lockfiles,
                    files=facts.manifests,
                    images={"dart-flutter": EngineeringSettings().flutter_sandbox_image},
                    plan=plan,
                )
            except ValidationConfigError as exc:
                # A command from the repository's own files that the check-list loader refuses
                # (shell syntax, say) must not fail the whole workflow: onboarding goes on
                # without a drafted list, and the CI-checks gate reports "no check list" as it
                # does for a repository without commands.
                reason = scrub(str(exc).strip() or type(exc).__name__)
                warning = f"CI check-list draft skipped: {reason}"
                logger.warning("%s: %s", ref.project_path, warning)
                self._record(
                    workflow_id,
                    AuditEventType.VALIDATION_CONFIG_DRAFTED,
                    project_path=ref.project_path,
                    skipped=True,
                    warning=warning,
                )
                step.result = warning
                step.ok = False
                return ref
            step.result = (
                "draft ready"
                if draft is not None
                else "nothing to draft (a check list already exists, or no command was found)"
            )
        return ref

    def _unverified_languages(self, project_path: str, registry: Any) -> frozenset[str]:
        """Languages of a stack that was written into the registry for this project but has not
        passed its check in the sandbox yet.

        Writing a stack's files makes the registry list its languages at once, so asking the
        registry alone said "supported" for a stack whose image failed verification, and resuming
        the workflow went straight on to the PM Agent with no usable sandbox. A stack counts only
        once its proposal is verified.
        """
        # Imported here: ``gtaf_factory.orchestrator.stacks`` imports this module.
        from gtaf_factory.orchestrator.stacks.service import StackProposalService

        row = StackProposalService(self._db).unverified(project_path)
        if row is None:
            return frozenset()
        return frozenset(
            lang
            for name in row.added
            if name in registry.toolchains
            for lang in registry.toolchains[name].languages
        )

    def _pin(
        self, workflow_id: uuid.UUID, ref: RepoProfileRef, previous: RepoProfileRef | None
    ) -> None:
        workflow = self._db.get(Workflow, workflow_id)
        if workflow is None or workflow.repo_profile_id == ref.profile_id:
            return
        workflow.repo_profile_id = ref.profile_id
        self._db.flush()
        self._record(
            workflow_id,
            AuditEventType.REPO_PROFILE_PINNED,
            previous_profile_id=str(previous.profile_id) if previous else None,
            **ref.run_metadata(),
        )

    def _fail(self, workflow_id: uuid.UUID, category: str, message: str) -> None:
        """Move the workflow to FAILED (through PM_RUNNING, the stage onboarding belongs to)."""
        workflow = self._db.get(Workflow, workflow_id)
        if workflow is not None:
            machine = WorkflowStateMachine()
            machine.add_listener(make_audit_listener(self._db, actor_type=AuditActorType.SYSTEM))
            if workflow.current_state in (
                WorkflowState.NEW,
                WorkflowState.AWAITING_PRODUCT_APPROVAL,
            ):
                machine.transition(self._db, workflow, WorkflowState.PM_RUNNING)
            if workflow.current_state is WorkflowState.PM_RUNNING:
                machine.transition(self._db, workflow, WorkflowState.FAILED)
        # Not committed here: the stage runner commits on this error, like on a PM failure.
        raise RepoOnboardingFailedError(category, scrub(message))

    # -- audit ----------------------------------------------------------------------------

    def _record(self, workflow_id: uuid.UUID, event: AuditEventType, **metadata: Any) -> None:
        self._audit.record(
            workflow_id=workflow_id,
            event_type=event,
            actor_type=AuditActorType.SYSTEM,
            actor_id=ACTOR_ID,
            metadata={"schema_version": PROFILE_SCHEMA_VERSION, **metadata},
        )
