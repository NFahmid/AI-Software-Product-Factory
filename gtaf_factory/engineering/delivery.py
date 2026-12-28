"""The delivery half, wired: Engineering (Docker + OpenCode), CI, Review, correction loop, Draft MR.

The HTTP API has no endpoint for these stages. ``gtaf_factory.engineering.demo_run`` and the CLI both need the
same real services wired the same way, so the wiring lives here, once: a ``DeliveryStack`` bundles
the engineering dependencies and a ``GraphDeps`` for the delivery graph
(``gtaf_factory.orchestrator.graph.build.build_delivery_graph``).

This always builds the *pushing* stack (a feature branch on ``GITLAB_TARGET_PROJECT`` and a Draft
MR): there is no useful dry run of the whole loop, because CI and the review read the pushed
branch and the MR step needs the real GitLab API. Nothing here can merge or approve.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph
from sqlalchemy.orm import Session

from gtaf_factory.agents.engineer.factory import get_harness
from gtaf_factory.agents.engineer.harness import AgentActivity
from gtaf_factory.agents.reviewer import ReviewerAgent
from gtaf_factory.agents.visual_review.agent import VisualReviewAgent
from gtaf_factory.database.config import Settings
from gtaf_factory.database.config import settings as app_settings
from gtaf_factory.database.models.artefact import Artefact
from gtaf_factory.factory_common.progress import ProgressSink
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager
from gtaf_factory.integrations.llm.factory import (
    build_reviewer_llm_provider,
    build_visual_review_llm_provider,
)
from gtaf_factory.integrations.llm.provider import LLMProvider
from gtaf_factory.orchestrator.ci import gate_policy_from_engine
from gtaf_factory.orchestrator.ci.gitlab_workspace import GitLabWorkspaceProvider
from gtaf_factory.orchestrator.ci.step import CiStepService
from gtaf_factory.orchestrator.device_checks import device_test_checks_for_workflows
from gtaf_factory.orchestrator.engineer.run import EngineeringDeps, run_engineering
from gtaf_factory.orchestrator.engineer.run_models import (
    CommandStep,
    EngineeringRunOptions,
    EngineeringRunResult,
    EngineeringSettings,
    RepositoryConfig,
)
from gtaf_factory.orchestrator.engineer.step import EngineeringStepService
from gtaf_factory.orchestrator.escalation import EscalationService
from gtaf_factory.orchestrator.graph.build import build_delivery_graph
from gtaf_factory.orchestrator.graph.deps import GraphDeps
from gtaf_factory.orchestrator.merge_request.service import DraftMergeRequestService
from gtaf_factory.orchestrator.quality_checks import quality_host_checks_for_workflows
from gtaf_factory.orchestrator.review import GitLabDiffSource, ReviewService, ReviewStepService
from gtaf_factory.orchestrator.ui_check.preview import PreviewDeps, visual_checks_for
from gtaf_factory.orchestrator.ui_check.service import host_checks_for_workflows
from gtaf_factory.orchestrator.validation_configs.service import ValidationConfigService
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.sandbox import DockerCli, DockerRunner, SandboxSettings, build_sandbox_policy
from gtaf_factory.validation_engine.config import DeviceTestsConfig, PreviewConfig
from gtaf_factory.validation_engine.recording import HostCheck

#: Where the delivery graph may be (re-)entered: each step is re-entrant, so a finished CI result
#: or review is reused, never regenerated.
DELIVERY_START = {
    "READY_FOR_IMPLEMENTATION": "engineering",
    "CHANGES_REQUIRED": "engineering",
    "ENGINEERING_RUNNING": "engineering",
    "CI_RUNNING": "ci",
    "REVIEW_RUNNING": "review",
    "REVIEW_PASSED": "merge_request",
    "DRAFT_MR_CREATED": "merge_request",
}


class DeliveryConfigError(Exception):
    """The delivery half cannot be wired from the current settings; the message says why."""


@dataclass
class DeliveryStack:
    engine: PolicyEngine
    gitlab: GitLabService
    deps: EngineeringDeps
    options: EngineeringRunOptions
    repository: RepositoryConfig
    target_project: str
    graph_deps: GraphDeps
    review_service: ReviewService | None = None
    #: Reads the diff of an engineering run from the pushed branch (read-only): what the
    #: Reviewer is given, and what the CLI shows when a person opens "Files changed".
    diff_source: GitLabDiffSource | None = None

    def graph(self, checkpointer: BaseCheckpointSaver, start: str) -> CompiledStateGraph:
        return build_delivery_graph(
            self.graph_deps,
            checkpointer,
            start=start,  # type: ignore[arg-type]
        )


def default_repository(
    gl: GitLabSettings,
    eng: EngineeringSettings,
    configs: ValidationConfigService | None = None,
) -> RepositoryConfig:
    """The repository an existing workflow is worked on: the configured target project, into the
    configured base branch (``GITLAB_BASE_BRANCH``; empty is refused later, never guessed).

    The tests the engineering run executes, and the commands the Engineering Agent is told to run,
    come from the repository's validation config (what CI runs) when it has one;
    ``ENGINEERING_TEST_COMMAND`` is only the fallback for a repository without one.
    """
    name = gl.require_target_project()
    test_command = eng.engineering_test_command.split()
    commands: list[str] = []
    test_source = "ENGINEERING_TEST_COMMAND (the validation config has no test check)"
    image: str | None = None
    setup_commands: list[list[str]] = []
    setup_steps: list[CommandStep] = []
    test_steps: list[CommandStep] = []
    if configs is not None:
        image, setup_commands = configs.effective_setup(name)
        steps = configs.effective_steps(name)
        if steps is not None:
            setup_steps = [_step(s) for s in steps.setup]
            test_steps = [_step(s) for s in steps.tests]
    effective = configs.effective_commands(name) if configs is not None else None
    if effective is not None:
        argv, commands = effective
        test_command = argv or test_command
        check = configs.test_check_name(name) if argv and configs is not None else None
        if check is not None:
            test_source = f"the '{check}' check of the validation config"
    elif configs is None:
        test_source = "ENGINEERING_TEST_COMMAND"
    return RepositoryConfig(
        name=name,
        base_branch=gl.base_branch_override or "",
        test_command=test_command,
        validation_commands=commands,
        test_source=test_source,
        sandbox_image=image,
        setup_commands=setup_commands,
        setup_steps=setup_steps,
        test_steps=test_steps,
    )


def _step(step: Any) -> CommandStep:
    return CommandStep(
        name=step.name,
        command=list(step.argv),
        working_directory=step.working_directory,
        timeout_seconds=step.timeout_seconds,
        env=dict(getattr(step, "env", {}) or {}),
        offline=bool(getattr(step, "offline", False)),
        tolerant=bool(getattr(step, "tolerant", False)),
    )


def _host_checks(
    db: Session,
    app: Settings,
    engine: PolicyEngine,
    cli: DockerCli,
    workspace_root: str,
    configs: ValidationConfigService,
    runner: DockerRunner | None = None,
    image: str | None = None,
) -> Callable[[uuid.UUID, Artefact], list[HostCheck]]:
    """The CI step's host checks: the UI consistency check, and the visual check for
    repositories whose validation config has a ``preview`` section."""
    ui_checks = _with_quality_checks(
        host_checks_for_workflows(db),
        quality_host_checks_for_workflows(db, runner=runner, image=image),
    )
    ui_checks = _with_quality_checks(
        ui_checks,
        device_test_checks_for_workflows(
            config_for=lambda run: _device_tests_config(configs, run),
            default_backend=app.device_test_backend or None,
            artifacts_dir=Path(app.device_test_artifacts_dir),
        ),
    )
    if not app.ui_preview_enabled:
        return ui_checks
    preview_runner = DockerRunner(
        engine,
        cli=cli,
        settings=SandboxSettings(
            factory_workspace_root=workspace_root,
            sandbox_proxy_network=app.preview_proxy_network,
            sandbox_proxy_url=app.preview_proxy_url,
            sandbox_npm_registry=app.preview_npm_registry_url or None,
            sandbox_image_allowed_prefixes="ai-factory-preview:",
        ),
    )
    # The repository's own image (Flutter), run with no network: the stacks the preview image
    # cannot draw are drawn by their own tooling (orchestrator/ui_check/flutter_preview.py).
    stack_runner = DockerRunner(
        engine, cli=cli, settings=SandboxSettings(factory_workspace_root=workspace_root)
    )
    agent = (
        VisualReviewAgent(
            build_visual_review_llm_provider(app), temperature=app.visual_review_temperature
        )
        if app.openrouter_api_key.get_secret_value()
        else None
    )
    visual_checks = visual_checks_for(
        db,
        PreviewDeps(
            runner=preview_runner,
            image=app.preview_sandbox_image,
            report_dir=Path(app.ui_preview_report_dir),
            agent=agent,
            model=app.visual_review_model,
            stack_runner=stack_runner,
        ),
        config_for=lambda run: _preview_config(configs, run),
    )

    def host_checks(workflow_id: uuid.UUID, run: Artefact) -> list[HostCheck]:
        return [*ui_checks(workflow_id, run), *visual_checks(workflow_id, run)]

    return host_checks


def _with_quality_checks(
    ui: Callable[[uuid.UUID, Artefact], list[HostCheck]],
    quality: Callable[[uuid.UUID, Artefact], list[HostCheck]],
) -> Callable[[uuid.UUID, Artefact], list[HostCheck]]:
    def both(workflow_id: uuid.UUID, run: Artefact) -> list[HostCheck]:
        return [*ui(workflow_id, run), *quality(workflow_id, run)]

    return both


def _device_tests_config(
    configs: ValidationConfigService, run: Artefact
) -> DeviceTestsConfig | None:
    repository = (run.content.get("repository") or {}).get("name")
    if not isinstance(repository, str) or not repository:
        return None
    try:
        return configs.load(repository).device_tests
    except Exception:  # noqa: BLE001 - no config: no device tests (CI reports the config itself)
        return None


def _preview_config(configs: ValidationConfigService, run: Artefact) -> PreviewConfig | None:
    repository = (run.content.get("repository") or {}).get("name")
    if not isinstance(repository, str) or not repository:
        return None
    try:
        config = configs.load(repository)
    except Exception:  # noqa: BLE001 - no config: no visual check (CI reports the config itself)
        return None
    preview = config.preview
    if preview is not None and preview.kind == "flutter" and not preview.image:
        preview = preview.model_copy(update={"image": config.image})  # named once, in the config
    return preview


def _activity_reporter(progress: ProgressSink) -> Callable[[AgentActivity], None]:
    """Tell ``progress`` what the coding agent does while it works (observation only)."""

    def report(activity: AgentActivity) -> None:
        try:
            progress.activity("engineering", activity.kind, activity.text, activity.detail)
        except Exception:  # noqa: BLE001 - an observer must not break the run it watches
            pass

    return report


def build_delivery_stack(
    db: Session,
    *,
    repository: RepositoryConfig | None = None,
    keep_workspace: bool = False,
    eng: EngineeringSettings | None = None,
    gl: GitLabSettings | None = None,
    gitlab_service: GitLabService | None = None,
    reviewer_llm: LLMProvider | None = None,
    progress: ProgressSink | None = None,
    app: Settings | None = None,
) -> DeliveryStack:
    """Wire the real services for one unit of work (``db``) against ``GITLAB_TARGET_PROJECT``.

    ``gl`` / ``eng`` / ``app`` replace the ``.env`` settings when the session works on another
    repository (``gtaf_factory.cli.target.ResolvedSettings.delivery_kwargs``).

    Raises ``DeliveryConfigError`` when the target project is not on
    ``ENGINEERING_ALLOWED_PROJECTS``.
    """
    eng = eng or EngineeringSettings()
    gl = gl or GitLabSettings()
    # ``app``: the session's settings when it works on another repository with its own LLM key.
    app = app or app_settings
    target = gl.require_target_project()
    if target.casefold() not in {p.casefold() for p in eng.allowed_projects}:
        raise DeliveryConfigError(f"{target} is not on ENGINEERING_ALLOWED_PROJECTS; refusing.")
    configs = ValidationConfigService(db)
    repository = repository or default_repository(gl, eng, configs)

    # The image the repository's checks and coding agent run in: the one its validation config
    # names (a Flutter repository needs the Flutter SDK), else the default.
    image = repository.sandbox_image or eng.engineering_sandbox_image
    workspace_root = gl.factory_workspace_root
    engine = PolicyEngine.from_directory(None, workspace_root=workspace_root)
    sandbox_settings = SandboxSettings(factory_workspace_root=workspace_root)
    cli = DockerCli(
        timeout_seconds=build_sandbox_policy(engine, sandbox_settings).cli_timeout_seconds
    )
    runner = DockerRunner(engine, cli=cli, settings=sandbox_settings)
    # The install steps (``flutter pub get``) are the only ones with a network: the install proxy,
    # which reaches only the package registries its operator listed (PREVIEW_EGRESS_ALLOWLIST).
    install_runner = DockerRunner(
        engine,
        cli=cli,
        settings=SandboxSettings(
            factory_workspace_root=workspace_root,
            sandbox_proxy_network=app.preview_proxy_network,
            sandbox_proxy_url=app.preview_proxy_url,
            sandbox_npm_registry=app.preview_npm_registry_url or None,
        ),
    )
    gitlab = gitlab_service or GitLabService(gl, policy=engine)
    workspaces = WorkspaceManager(workspace_root)

    secrets = [
        t.get_secret_value()
        for t in (gl.gitlab_read_token, gl.gitlab_write_token, gl.gitlab_mr_token)
        if t.get_secret_value()
    ]
    secrets += [
        key.get_secret_value()
        for key in (app.openrouter_api_key, app.reviewer_llm_api_key)
        if key.get_secret_value()
    ]

    harness = get_harness(app, runner=runner, sandbox_image=image)
    if progress is not None:
        harness.on_activity = _activity_reporter(progress)

    deps = EngineeringDeps(
        db=db,
        gitlab=gitlab,
        runner=runner,
        policy=engine,
        workspaces=workspaces,
        harness=harness,
        repository=repository,
        allowed_projects={p.casefold() for p in eng.allowed_projects},
        model=app.opencode_model,
        task_timeout_seconds=app.opencode_timeout_seconds,
        sandbox_image=image,
        docker_cli=cli,
        install_runner=install_runner,
        known_secrets=secrets,
        progress=progress,
    )
    options = EngineeringRunOptions(
        push=True,
        keep_workspace=keep_workspace,
        push_on_test_failure=eng.engineering_push_on_test_failure,
    )

    def run(wf_id: uuid.UUID, iteration: int) -> EngineeringRunResult:
        return run_engineering(wf_id, iteration, deps=deps, options=options)

    escalation = EscalationService(db, policy=engine)
    ci = CiStepService(
        db,
        runner=runner,
        workspaces=GitLabWorkspaceProvider(gitlab, workspaces, db),
        gate_policy=gate_policy_from_engine(engine),
        config_loader=configs.load,
        image=image,
        known_secrets=secrets,
        install_runner=install_runner,
        host_checks_for=_host_checks(
            db, app, engine, cli, workspace_root, configs, runner=runner, image=image
        ),
        progress=progress,
    )
    diff_source = GitLabDiffSource(gitlab, workspaces, db)
    review_service = ReviewService(
        db,
        ReviewerAgent(
            reviewer_llm or build_reviewer_llm_provider(app),
            temperature=app.reviewer_temperature,
        ),
        diff_source,
        config=app,
        progress=progress,
    )
    graph_deps = GraphDeps(
        None,  # type: ignore[arg-type]  # the delivery graph does not use the PM/Design services
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        ci_step_service=ci,
        engineering_step_service=EngineeringStepService(db, run, policy=engine),
        review_step_service=ReviewStepService(db, review_service, escalation=escalation),
        merge_request_service=DraftMergeRequestService(
            db, gitlab, repository=repository, policy=engine
        ),
    )
    return DeliveryStack(
        engine=engine,
        gitlab=gitlab,
        deps=deps,
        options=options,
        repository=repository,
        target_project=target,
        graph_deps=graph_deps,
        review_service=review_service,
        diff_source=diff_source,
    )
