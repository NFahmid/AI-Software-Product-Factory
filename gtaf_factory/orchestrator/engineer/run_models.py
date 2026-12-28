"""Configuration and result models for ``run_engineering`` (see ``gtaf_factory.orchestrator.engineer.run``).

Nothing here can carry a credential: results hold ids, SHAs, counts and redacted text only.
"""

from __future__ import annotations

import shlex
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from gtaf_factory.sandbox.policies import default_image
from gtaf_factory.validation_engine.stacks import FLUTTER_IMAGE

DEFAULT_TEST_COMMAND: tuple[str, ...] = ("pytest", "-q", "-p", "no:cacheprovider")
RunStatus = Literal["SUCCEEDED", "FAILED"]
# preflight .. record, in the order the run executes them.
Phase = Literal[
    "preflight",
    "workspace",
    "clone",
    "branch",
    "setup",
    "baseline",
    "context",
    "harness",
    "policy_check",
    "post_run_tests",
    "commit",
    "push",
]


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class EngineeringSettings(BaseSettings):
    """Environment-driven settings of the engineering run (``.env`` is read too)."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", env_ignore_empty=True
    )

    # Comma-separated "group/project" paths (or numeric ids) the run may work on. Empty
    # refuses every repository.
    engineering_allowed_projects: str = ""
    engineering_sandbox_image: str = Field(default_factory=lambda: default_image())
    # The image of Dart / Flutter repositories (``sandbox/bundles/dart-flutter/Dockerfile``, generated): the Flutter SDK
    # and the same coding agent. A repository's validation config names the image it uses
    # (``image:``); a drafted check list for a Flutter repository names this one.
    flutter_sandbox_image: str = FLUTTER_IMAGE
    engineering_test_command: str = " ".join(DEFAULT_TEST_COMMAND)
    # Default False: when the tests fail after the agent ran, nothing is committed or pushed.
    engineering_push_on_test_failure: bool = False

    @property
    def allowed_projects(self) -> frozenset[str]:
        return frozenset(
            part.strip().casefold()
            for part in self.engineering_allowed_projects.split(",")
            if part.strip()
        )

    @property
    def test_command(self) -> list[str]:
        return shlex.split(self.engineering_test_command)


class CommandStep(_Strict):
    """One check of the repository's check list as the run executes it: a command and the folder
    it runs in (relative to the repository root)."""

    name: str = Field(min_length=1)
    command: list[str] = Field(min_length=1)
    working_directory: str = "."
    timeout_seconds: int | None = Field(default=None, gt=0)
    #: The check's own environment (validation config ``env``: placeholders, a settings module).
    env: dict[str, str] = Field(default_factory=dict)
    #: A setup step with no network (a preparation step that generates code), not an install.
    offline: bool = False
    #: A setup step whose failure does not stop the run (``required: false`` in the config).
    tolerant: bool = False

    @property
    def workdir(self) -> str | None:
        return None if self.working_directory == "." else self.working_directory

    @property
    def shown(self) -> str:
        text = shlex.join(self.command)
        return text if self.working_directory == "." else f"cd {self.working_directory} && {text}"


class RepositoryConfig(_Strict):
    """The target repository as the run knows it."""

    name: str = Field(min_length=1)
    base_branch: str = Field(min_length=1)
    test_command: list[str] = Field(default_factory=lambda: list(DEFAULT_TEST_COMMAND))
    #: Where ``test_command`` comes from, in words, for a failure message ("the 'test' check of
    #: the validation config", "ENGINEERING_TEST_COMMAND ...").
    test_source: str = "the configured test command"
    #: Every command CI will run for this repository (its validation config), shown to the
    #: Engineering Agent so it runs the same checks before the push. Empty: ``test_command``.
    validation_commands: list[str] = Field(default_factory=list)
    #: The sandbox image this repository's checks and coding agent run in; None: the default one.
    sandbox_image: str | None = None
    #: Install steps (argument lists) done before the baseline with the install proxy as the only
    #: network, e.g. ``flutter pub get``: they fetch the dependencies so everything after runs
    #: offline. They come from the validation config's checks with ``network: proxy``.
    setup_commands: list[list[str]] = Field(default_factory=list)
    #: The same install steps with the folder each runs in; when set, they replace
    #: ``setup_commands``.
    setup_steps: list[CommandStep] = Field(default_factory=list)
    #: Every required test check of the validation config (one per part of the repository, each
    #: in its folder): the baseline and the post-run tests run all of them. Empty: ``test_command``
    #: at the repository root.
    test_steps: list[CommandStep] = Field(default_factory=list)

    @field_validator("test_command")
    @classmethod
    def _non_empty(cls, value: list[str]) -> list[str]:
        if not value or not all(isinstance(part, str) and part for part in value):
            raise ValueError("test_command must be a non-empty list of non-empty strings")
        return value


class EngineeringRunOptions(_Strict):
    # Fixed run id (``eng-...``), for reproducible tests; generated when omitted.
    run_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,39}$")
    # False = dry run: everything except the push (the commit still happens locally).
    push: bool = True
    keep_workspace: bool = False
    push_on_test_failure: bool = False
    max_log_chars: int = Field(default=200_000, gt=0)
    # Retries still allowed across all steps of this run; ``None`` = the policy's
    # ``engineering.global_max_retries``. Resume lowers it by what earlier runs spent.
    retry_budget: int | None = Field(default=None, ge=0)
    max_patch_bytes: int = Field(default=200_000, gt=0)


class TestRunSummary(_Strict):
    __test__ = False  # not a pytest class

    phase: Literal["baseline", "post_run"]
    command: list[str]
    status: str
    exit_code: int | None
    passed: bool
    tests_passed: int | None = None
    tests_failed: int | None = None
    tests_errors: int | None = None
    duration_seconds: float
    container_id: str = ""
    container_removed: bool = True
    network_mode: str = ""
    output_tail: str = ""
    #: Every command that ran, as typed from the root (``cd frontend && npx jest``), when the run
    #: had more than one test check.
    commands: list[str] = Field(default_factory=list)
    #: The check that failed first (its name in the validation config), if any.
    failed_check: str | None = None
    failed_directory: str | None = None


class PolicyCheckSummary(_Strict):
    stage: str
    passed: bool
    changed_files: list[str] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)
    integrity_findings: int = 0


class FileChangeSummary(_Strict):
    path: str
    status: str
    additions: int
    deletions: int


class EngineeringRunResult(BaseModel):
    """JSON-serialisable outcome of one run. ``status`` is ``SUCCEEDED`` only when everything
    required for the requested mode (commit, push, tests) happened."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    workflow_id: str
    iteration: int
    status: RunStatus = "FAILED"
    # Where the run stopped (None on success) and why.
    failed_phase: str | None = None
    error_category: str | None = None
    error_rule_id: str | None = None
    error_message: str | None = None
    error_details: dict[str, Any] = Field(default_factory=dict)
    # The redacted traceback of the exception that ended the run, for the failure report.
    error_traceback: str | None = None

    story_id: str | None = None
    branch: str | None = None
    base_branch: str | None = None
    base_sha_before: str | None = None
    base_sha_after: str | None = None
    commit_sha: str | None = None
    pushed: bool = False
    remote_branch_sha: str | None = None
    changed_files: list[str] = Field(default_factory=list)
    diff_files: list[FileChangeSummary] = Field(default_factory=list)
    patch_preserved: bool = False
    # What the change ledger the engineer left in the workspace says (see ledger.py).
    ledger: dict[str, Any] | None = None

    baseline: TestRunSummary | None = None
    post_run_tests: TestRunSummary | None = None
    policy_checks: list[PolicyCheckSummary] = Field(default_factory=list)
    # What a person must see before CI runs on this change set (engineering.risky_changes):
    # ``{kind, path, detail}``. Non-empty -> the workflow waits in AWAITING_CHANGE_APPROVAL.
    risky_changes: list[dict[str, str]] = Field(default_factory=list)

    harness_name: str | None = None
    harness_status: str | None = None
    model: str | None = None
    provider: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    estimated_cost_usd: float | None = None

    # Traceability: story -> design -> context manifest -> engineering run -> logs.
    story_artefact_id: str | None = None
    design_artefact_id: str | None = None
    context_manifest_id: str | None = None
    engineering_run_artefact_id: str | None = None
    logs_artefact_id: str | None = None
    agent_execution_id: str | None = None

    # -- failure handling ---------------------------------------------------
    # The classified failure (category, reason, retryable, recommended action, diagnostics);
    # ``error_category`` above stays the failing layer's own category string.
    failure: dict[str, Any] | None = None
    retry_count: int = 0
    attempts: list[dict[str, Any]] = Field(default_factory=list)
    needs_human_intervention: bool = False
    recommended_action: str | None = None
    # The state a resume restarts from (the latest VALID checkpoint before this run).
    last_valid_state: str | None = None
    # Cost of every harness attempt of this run, failed attempts included.
    total_input_tokens: int | None = None
    total_output_tokens: int | None = None
    total_cost_usd: float | None = None
    # Problems met while recording a failure (the original failure is never masked by them).
    handler_errors: list[str] = Field(default_factory=list)
    evidence_files: list[str] = Field(default_factory=list)
    resumed_from_run_artefact_id: str | None = None
    resume_number: int = 0

    initial_state: str | None = None
    final_state: str | None = None
    cleanup: dict[str, bool | None] = Field(default_factory=dict)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_seconds: float = 0.0

    @property
    def succeeded(self) -> bool:
        return self.status == "SUCCEEDED"
