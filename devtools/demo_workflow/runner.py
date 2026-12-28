"""The demo workflow's two operations: the full run once, and one agent at a time after that.

``run_full`` creates the demo workflow and drives it through the real pipeline exactly as
``factory`` does (every human decision is still a prompt answered by a person), then saves the
outputs as version 1 of each agent. ``rerun`` runs a single agent on the saved outputs of the agents
before it, inside a transaction that is rolled back (see ``rewind``), and saves what it produced as
the agent's next version.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from devtools.demo_workflow.capture import CAPTURE, code_fingerprint, execution_meta, lineages
from devtools.demo_workflow.rewind import (
    START_STATE,
    digest,
    drop_reviews,
    overlay,
    rewind,
    rolled_back_session,
)
from devtools.demo_workflow.statement import DEMO_STATEMENT, DEMO_TITLE
from devtools.demo_workflow.store import (
    AGENTS,
    LABELS,
    RERUNNABLE,
    UPSTREAM,
    DemoStore,
    DemoStoreError,
    Version,
)
from gtaf_factory.agents.pm.input import ProblemStatementInput
from gtaf_factory.api.schemas.workflow import WorkflowCreateRequest
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.driver import WorkflowDriver
from gtaf_factory.cli.screens.new_workflow import session_connection
from gtaf_factory.cli.screens.repos import ensure_workflow_credentials
from gtaf_factory.cli.ui.stream import StreamView
from gtaf_factory.cli.wiring import build_graph_deps, delivery_kwargs
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.factory_common.progress import ProgressSink
from gtaf_factory.orchestrator.repo_profile.context import pm_context
from gtaf_factory.orchestrator.review import ReviewService
from gtaf_factory.orchestrator.workflows.service import WorkflowService

ReviewFactory = Callable[[CliContext, Session, ProgressSink, uuid.UUID], ReviewService]


class DemoError(Exception):
    """Something the person has to fix before the demo can go on; the message says what."""


@dataclass
class DemoEnv:
    """What the demo runs against; the defaults are the real thing, tests swap the seams."""

    ctx: CliContext
    store: DemoStore = field(default_factory=DemoStore)
    #: Opens the always-rolled-back session a re-run happens in.
    scope: Callable[[], AbstractContextManager[Session]] = rolled_back_session
    #: Builds the Reviewer (with its diff source); None builds it from the delivery stack.
    review_service: ReviewFactory | None = None
    fingerprint: Callable[[str | None], dict[str, Any]] = code_fingerprint


@dataclass(frozen=True)
class Produced:
    content: dict[str, Any]
    meta: dict[str, Any]
    prompt_version: str | None


@dataclass(frozen=True)
class RerunResult:
    version: Version
    previous: Version | None
    laid: list[str]


@dataclass(frozen=True)
class FullRunResult:
    workflow_id: uuid.UUID
    state: str
    saved: list[Version]
    missing: list[str]


# ----- the full run -------------------------------------------------------------------------------


def create_demo_workflow(env: DemoEnv, statement: str, title: str) -> uuid.UUID:
    ctx = env.ctx
    request = WorkflowCreateRequest(title=title, description=statement)
    with ctx.session() as db:
        service = WorkflowService(db)
        workflow = service.create_workflow(
            title=request.title,
            description=request.description,
            source=request.source,
            context=request.context,
            created_by=ctx.actor.actor_id,
            repo_connection_id=session_connection(ctx),
        )
        service.commit()
        workflow_id = workflow.workflow_id
    project = ctx.targets.target.project_path if ctx.targets is not None else ""
    env.store.write_manifest(
        {
            "workflow_id": str(workflow_id),
            "title": title,
            "statement": statement,
            "project": project,
            "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "created_by": ctx.actor.actor_id,
            "state": "NEW",
        }
    )
    return workflow_id


def workflow_id_of(env: DemoEnv) -> uuid.UUID:
    return uuid.UUID(str(env.store.manifest()["workflow_id"]))


def run_full(
    env: DemoEnv, *, statement: str = DEMO_STATEMENT, title: str = DEMO_TITLE, resume: bool = False
) -> FullRunResult:
    """Run the demo workflow through the whole pipeline, then save what each agent produced."""
    store = env.store
    if resume:
        workflow_id = workflow_id_of(env)
    else:
        if store.exists():
            raise DemoError(
                "A demo workflow already exists. Continue it with `factory demo init --resume`, "
                "or start over with `factory demo reset`."
            )
        workflow_id = create_demo_workflow(env, statement, title)
    try:
        WorkflowDriver(env.ctx).drive(workflow_id)
    finally:
        saved, missing, state = capture_full_run(env, workflow_id)
    return FullRunResult(workflow_id, state, saved, missing)


def capture_full_run(env: DemoEnv, workflow_id: uuid.UUID) -> tuple[list[Version], list[str], str]:
    """Save what the workflow holds as the agents' next versions (only what is new)."""
    store = env.store
    saved: list[Version] = []
    missing: list[str] = []
    with env.ctx.session() as db:
        workflow = db.get(Workflow, workflow_id)
        state = workflow.current_state.value if workflow is not None else "unknown"
        for agent in AGENTS:
            captured = CAPTURE[agent](db, workflow_id)
            if captured is None:
                missing.append(agent)
                continue
            latest = store.latest(agent)
            if latest is not None and digest(latest.content) == digest(captured.content):
                continue
            saved.append(
                store.save(
                    agent,
                    captured.content,
                    kind="full-run",
                    meta=captured.meta,
                    code=env.fingerprint(captured.meta.get("prompt_version")),
                )
            )
        found = lineages(db, workflow_id)
    store.update_manifest(state=state, lineages=found)
    return saved, missing, state


# ----- one agent ----------------------------------------------------------------------------------


def _run_pm(
    env: DemoEnv, ctx: CliContext, db: Session, wf: uuid.UUID, view: ProgressSink
) -> Produced:
    """The PM stage as the pipeline runs it, but on the repository profile already pinned."""
    deps = build_graph_deps(ctx, db, progress=view, workflow_id=wf)
    context = deps.workflow_service.get_pm_run_context(wf)
    extra: dict[str, Any] = {}
    if deps.repo_profile_service is not None:
        pinned = deps.repo_profile_service.pinned(wf)
        if pinned is not None:
            extra["repo_profile"] = pm_context(pinned)
    result = deps.pm_service.run(
        wf,
        ProblemStatementInput(
            title=context.problem_title,
            description=context.problem_description,
            attachments=context.attachments,
        ),
        context.research_artefact_id,
        **extra,
    )
    story = result.user_story_artefact
    return Produced(
        {
            "opportunity": result.opportunity_artefact.content,
            "user_story": story.content,
        },
        {**execution_meta(db, story), "attempts": result.attempts},
        story.prompt_version,
    )


def _run_design(
    env: DemoEnv, ctx: CliContext, db: Session, wf: uuid.UUID, view: ProgressSink
) -> Produced:
    deps = build_graph_deps(ctx, db, progress=view, workflow_id=wf)
    context = deps.workflow_service.get_design_run_context(wf)
    result = deps.design_service.run(wf, context.user_story_artefact_id)
    design = result.design_artefact
    return Produced(
        design.content,
        {**execution_meta(db, design), "attempts": result.attempts},
        design.prompt_version,
    )


def _review_service(
    env: DemoEnv, ctx: CliContext, db: Session, wf: uuid.UUID, view: ProgressSink
) -> ReviewService:
    if env.review_service is not None:
        return env.review_service(ctx, db, view, wf)
    ctx.delivery_config_check()
    factory = ctx.delivery_factory
    if factory is None:
        raise DemoError("The delivery half is not wired in this session.")
    stack = factory(db, progress=view, **delivery_kwargs(ctx, db, wf))
    if stack.review_service is None:
        raise DemoError("The Reviewer is not available in this configuration.")
    return stack.review_service


def _run_review(
    env: DemoEnv, ctx: CliContext, db: Session, wf: uuid.UUID, view: ProgressSink
) -> Produced:
    result = _review_service(env, ctx, db, wf, view).run(wf)
    artefact = result.review_artefact
    meta = execution_meta(db, artefact)
    meta["attempts"] = result.attempts
    return Produced(result.content, meta, artefact.prompt_version)


RUNNERS = {"pm": _run_pm, "design": _run_design, "review": _run_review}


@contextmanager
def _same_session(db: Session):  # type: ignore[no-untyped-def]
    yield db


def rerun(env: DemoEnv, agent: str, note: str = "") -> RerunResult:
    """Run ``agent`` alone on the saved outputs of the agents before it; save its next version.

    Nothing in the database changes (see ``devtools.demo_workflow.rewind``). A failed run saves
    nothing.
    """
    store, ctx = env.store, env.ctx
    if agent not in RERUNNABLE:
        raise DemoError(
            f"{LABELS.get(agent, agent)} cannot be re-run on its own: it needs a real push and "
            "the sandbox. Re-run the whole workflow with `factory demo reset` and "
            f"`factory demo init`. Re-runnable: {', '.join(RERUNNABLE)}."
        )
    workflow_id = workflow_id_of(env)
    for upstream in UPSTREAM[agent]:
        store.require_latest(upstream)  # the agents before it must have run
    if not ensure_workflow_credentials(ctx, workflow_id):
        raise DemoError("The repository's credentials are needed first.")
    ctx.config_check()

    view = StreamView(
        ctx.console, ctx.glyphs, plain=ctx.plain, title="Reviewer" if agent == "review" else None
    )
    with env.scope() as db:
        laid = overlay(
            db, workflow_id, store, [a for a in UPSTREAM[agent] if a in ("pm", "design")]
        )
        rewind(db, workflow_id, START_STATE[agent])
        if agent == "review":
            drop_reviews(db, workflow_id)
        scoped = replace(ctx, session=lambda: _same_session(db))
        with view:
            produced = RUNNERS[agent](env, scoped, db, workflow_id, view)
    previous = store.latest(agent)
    saved = store.save(
        agent,
        produced.content,
        kind="rerun",
        meta=produced.meta,
        code=env.fingerprint(produced.prompt_version),
        note=note,
    )
    return RerunResult(saved, previous, laid)


__all__ = [
    "DemoEnv",
    "DemoError",
    "DemoStoreError",
    "FullRunResult",
    "RerunResult",
    "capture_full_run",
    "rerun",
    "run_full",
]
