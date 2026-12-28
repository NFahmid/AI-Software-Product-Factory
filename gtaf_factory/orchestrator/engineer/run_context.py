"""Shared state and collaborators of an engineering run.

Lives apart from ``run.py`` so that the success path (``run.py``), the failure handler
(``failure_handler.py``) and resume (``resume.py``) can all use the same context without
importing each other. ``run.py`` re-exports the public names.

Nothing here can carry a credential: ``clean``/``clean_obj`` redact every known secret value
before anything is audited or stored.
"""

from __future__ import annotations

import random
import time
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy.orm import Session

from gtaf_factory.agents.engineer.context.models import AssembledContext
from gtaf_factory.agents.engineer.failures import (
    AttemptRecord,
    EngineeringFailure,
    RecommendedAction,
    classify,
)
from gtaf_factory.agents.engineer.harness import CodingHarness
from gtaf_factory.agents.engineer.models import CodingResult
from gtaf_factory.agents.engineer.retry import RetryBudget, RetryLog, RetrySpecLike, run_with_retry
from gtaf_factory.database.models.agent_execution import AgentExecution
from gtaf_factory.database.models.artefact import Artefact
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.factory_common.network import NetworkEvent, add_listener, wait_if_offline
from gtaf_factory.factory_common.progress import ProgressSink
from gtaf_factory.factory_common.redaction import redact_secrets
from gtaf_factory.integrations.gitlab.models import (
    BranchInfo,
    CloneResult,
    CommitInfo,
    DiffResult,
    PushResult,
    RepositoryVerification,
)
from gtaf_factory.integrations.gitlab.workspace import Workspace, WorkspaceManager
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.engineer.run_models import (
    EngineeringRunOptions,
    EngineeringRunResult,
    RepositoryConfig,
)
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.sandbox import SandboxResult, SandboxSpec
from gtaf_factory.sandbox.policies import SandboxPolicy

ACTOR_ID = "engineering_run"
AGENT_TYPE = "engineer"
RUN_ARTEFACT_SCHEMA = "engineering-run/2"
OUTPUT_TAIL_CHARS = 4000
SANDBOX_ENV = {"PYTHONDONTWRITEBYTECODE": "1"}
OMITTED = "[omitted: secret scan hit]"
ORPHAN_LABEL = "ai-factory.workflow_id"


# ----- collaborators, as the run sees them (no merge-request operation on purpose) ----------


class GitLabLike(Protocol):
    def verify_repository(
        self, workflow_id: str, *, force_refresh: bool = False
    ) -> RepositoryVerification: ...
    def get_remote_ref_sha(self, workflow_id: str, ref: str) -> str: ...
    def clone_repository(
        self, workspace: Workspace, *, depth: int | None = None
    ) -> CloneResult: ...
    def checkout_base_branch(self, workspace: Workspace) -> Any: ...
    def create_feature_branch(
        self,
        workspace: Workspace,
        story_id: str,
        title: str,
        if_exists: Any = "fail",
        *,
        branch_name: str | None = None,
    ) -> BranchInfo: ...
    def commit_changes(
        self,
        workspace: Workspace,
        workflow_id: str,
        story_id: str,
        message_summary: str,
        engineering_run_id: str | None = None,
    ) -> CommitInfo: ...
    def push_branch(self, workspace: Workspace) -> PushResult: ...
    def get_diff(self, workspace: Workspace, max_bytes: int | None = None) -> DiffResult: ...


class RunnerLike(Protocol):
    @property
    def policy(self) -> SandboxPolicy: ...

    def run(self, spec: SandboxSpec, *, context: Any = "validation") -> SandboxResult: ...


class DockerCliLike(Protocol):
    def run(
        self,
        args: Any,
        *,
        check: bool = True,
        timeout: float | None = None,
        secret_env: Any = None,
    ) -> Any: ...
    def inspect_image(self, image: str) -> dict[str, Any] | None: ...
    def list_labelled(self, label: str) -> list[dict[str, str]]: ...
    def remove(self, name: str) -> None: ...


@dataclass
class EngineeringDeps:
    db: Session
    gitlab: GitLabLike
    runner: RunnerLike
    policy: PolicyEngine
    workspaces: WorkspaceManager
    harness: CodingHarness
    repository: RepositoryConfig
    allowed_projects: Collection[str]
    # "<provider>/<model>" exactly as the coding tool names it (``OPENCODE_MODEL``).
    model: str
    task_timeout_seconds: int
    sandbox_image: str | None = None
    docker_cli: DockerCliLike | None = None
    # Runs the install steps (``RepositoryConfig.setup_commands``) with the install proxy as the
    # network. None: ``runner`` with whatever proxy it is configured for.
    install_runner: RunnerLike | None = None
    # Every credential value this process holds, for exact-value redaction and the scan.
    known_secrets: Sequence[str] = ()
    # Passed to ``EngineeringContextAssembler`` (budget, strategy).
    context_options: Mapping[str, Any] = field(default_factory=dict)
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    # Injectable so tests never wait for a backoff; production uses the real ones.
    sleep: Callable[[float], None] = time.sleep
    rng: Callable[[], float] = random.random
    # Called after a failure a lost connection could have caused: waits (growing backoff) until the
    # machine is online again and returns True so the step is run again; False at once when the
    # machine is online. Injectable so tests never probe a real network.
    wait_for_network: Callable[[str], bool] = wait_if_offline
    # Where evidence is written when it cannot be stored as artefacts (store unavailable).
    evidence_dir: Path | None = None
    # A run still ``ENGINEERING_RUNNING`` after this long with no result is presumed dead.
    stale_after_seconds: int = 3600
    # Told which step the run is in (clone, install, tests, commit, push); observation only.
    progress: ProgressSink | None = None


class RunFailure(Exception):
    """A run step failed; carries the category and phase the result will record."""

    def __init__(
        self,
        category: str,
        phase: str,
        message: str,
        *,
        rule_id: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.phase = phase
        self.rule_id = rule_id
        self.details = dict(details or {})


def new_run_id() -> str:
    return f"eng-{uuid.uuid4().hex[:10]}"


def stamp_checkpoint(db: Session, checkpoint: Any) -> Any:
    """Give a checkpoint the real clock time. ``created_at`` defaults to the *transaction's*
    start, so checkpoints written in one transaction would tie and "latest" would be ambiguous;
    resume relies on the order of the VALID and FAILED checkpoints of a run."""
    checkpoint.created_at = datetime.now(UTC)
    db.add(checkpoint)
    db.flush()
    return checkpoint


@dataclass
class RunContext:
    deps: EngineeringDeps
    options: EngineeringRunOptions
    workflow_id: uuid.UUID
    iteration: int
    run_id: str = field(default_factory=new_run_id)
    phase: str = "preflight"
    started: bool = False
    monotonic_start: float = field(default_factory=time.monotonic)
    result: EngineeringRunResult = field(init=False)
    workflow: Workflow | None = None
    story: Artefact | None = None
    design: Artefact | None = None
    story_id: str = ""
    story_title: str = ""
    branch: str = ""
    base_branch: str = ""
    workspace: Workspace | None = None
    assembled: AssembledContext | None = None
    execution: AgentExecution | None = None
    coding: CodingResult | None = None
    digest_before: dict[str, str] = field(default_factory=dict)
    sandbox_snapshot: Any = None
    head_before: str = ""
    git_head_text: str = ""
    changed: frozenset[str] = frozenset()
    patch: str = ""
    patch_truncated: bool = False
    #: A successful run's own change (``patch`` is what a run that pushed nothing left behind).
    committed_patch: str = ""
    committed_patch_truncated: bool = False
    # The last failed harness attempt's work, copied before the retry's reset discarded it.
    attempt_patch: str = ""
    attempt_patch_truncated: bool = False
    attempt_changed: list[str] = field(default_factory=list)
    commit: Any = None
    diff: Any = None
    deferred_failure: RunFailure | None = None
    failure: RunFailure | None = None
    logs: dict[str, str] = field(default_factory=dict)
    # -- failure handling -----------------------------------------------------------------
    info: EngineeringFailure | None = None
    # The redacted traceback of the exception that ended the run (with its cause chain).
    traceback_text: str = ""
    failure_recorded: bool = False
    handler_errors: list[str] = field(default_factory=list)
    retry_log: RetryLog = field(default_factory=RetryLog)
    budget: RetryBudget = field(default_factory=lambda: RetryBudget(0))
    # Tokens and cost of *every* harness attempt, failed ones included.
    spent_input_tokens: int = 0
    spent_output_tokens: int = 0
    spent_cost_usd: Decimal = Decimal(0)
    spent_any: bool = False
    # At least one harness attempt reported a cost. Without it ``spent_cost_usd`` is a 0 that means
    # "unknown", and is stored as NULL, never as a cost of zero.
    spent_cost_reported: bool = False
    # The failed engineering run of this iteration that this run resumes (a new version of it).
    previous_run: Artefact | None = None
    resume_number: int = 0
    # A correction (iteration 2+): the commit the previous iteration pushed, which the branch
    # must still be at and which the new commit goes on top of.
    prior_commit: str = ""
    last_valid_state: str | None = None
    evidence_files: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.result = EngineeringRunResult(
            run_id=self.run_id,
            workflow_id=str(self.workflow_id),
            iteration=self.iteration,
            started_at=self.deps.clock(),
        )
        cap = self.options.retry_budget
        if cap is None:
            cap = self.deps.policy.engineering_retry().global_max_retries
        self.budget = RetryBudget(cap)

    # -- helpers -------------------------------------------------------------------------

    @property
    def wf(self) -> str:
        return str(self.workflow_id)

    @property
    def repo(self) -> Path:
        assert self.workspace is not None
        return self.workspace.repo_path

    def clean(self, text: str) -> str:
        return redact_secrets(str(text), self.deps.known_secrets)

    def clean_obj(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.clean(value)
        if isinstance(value, Mapping):
            return {str(k): self.clean_obj(v) for k, v in value.items()}
        if isinstance(value, list | tuple | set | frozenset):
            return [self.clean_obj(v) for v in value]
        return value

    def audit(self, event_type: AuditEventType, name: str, **metadata: Any) -> None:
        AuditService(self.deps.db).record(
            workflow_id=self.workflow_id,
            event_type=event_type,
            actor_type=AuditActorType.SYSTEM,
            actor_id=ACTOR_ID,
            metadata={
                "event": name,
                "run_id": self.run_id,
                "iteration": self.iteration,
                **self.clean_obj(metadata),
            },
        )

    def commit_db(self) -> None:
        self.deps.db.commit()

    # -- retries -------------------------------------------------------------------------

    def spec_for(self, failure: EngineeringFailure, step: str) -> RetrySpecLike | None:
        if failure.retry_key is None:
            return None
        return self.deps.policy.retry_for(failure.retry_key, step)

    def classify(self, subject: Any, step: str) -> EngineeringFailure:
        return classify(subject, step, scrub=self.clean)

    def retrying(
        self,
        step: str,
        fn: Callable[[], Any],
        *,
        reset: Callable[[EngineeringFailure], bool] | None = None,
    ) -> Any:
        """Run ``fn`` under the retry policy; every attempt is audited and kept in the log."""
        return run_with_retry(
            step,
            fn,
            specs=self.spec_for,
            budget=self.budget,
            log=self.retry_log,
            reset=reset,
            on_attempt=self._audit_attempt,
            network_wait=self._wait_for_network,
            sleep=self.deps.sleep,
            rng=self.deps.rng,
            scrub=self.clean,
        )

    def _wait_for_network(self, step: str, failure: EngineeringFailure) -> bool:
        """The machine may be offline: wait for it, leaving "lost" and "restored" in the audit trail
        (the front end shows the waiting itself). True means run the step again."""

        def record(event: NetworkEvent) -> None:
            if event.kind == "waiting":
                return
            self.audit(
                AuditEventType.TOOL_INVOCATION,
                f"network_{event.kind}",
                step=step,
                category=failure.category.value,
                reason=failure.reason.value,
                waited_seconds=round(event.waited_seconds, 1),
            )
            self.commit_db()

        remove = add_listener(record)
        try:
            return self.deps.wait_for_network(f"the {step} step")
        finally:
            remove()

    def _audit_attempt(self, record: AttemptRecord) -> None:
        if record.outcome == "failed":
            self.audit(
                AuditEventType.RETRY if record.will_retry else AuditEventType.FAILURE,
                "step_retry" if record.will_retry else "step_failed",
                **record.as_dict(),
            )

    @property
    def needs_human(self) -> bool:
        return self.info is not None and self.info.needs_human_intervention

    @property
    def recommended_action(self) -> RecommendedAction | None:
        return self.info.recommended_action if self.info is not None else None
