"""Running the delivery half from the CLI: Engineering, CI, Review, the correction loop, Draft MR.

The stages are the real services, wired by ``gtaf_factory.engineering.delivery.build_delivery_stack`` and run
by the same delivery graph ``gtaf_factory.engineering.demo_run`` uses (``build_delivery_graph``). This module
only watches and presents: it streams the graph's per-stage updates, shows each stage's stored
result, polls the database for the engineering phases, and asks before anything is pushed.

* Live push only. The whole loop needs the real remote (CI and the review read the pushed branch,
  the Draft MR needs the GitLab API), so without ``--allow-push`` this stops before delivery and
  says what it would do. A "dry run" of a real workflow would leave it in ``ENGINEERING_RUNNING``
  with a finished run, which the resume logic then refuses; that is why it is not offered.
* Before a delivery run that pushes, it shows the project, the base branch and the branch it will
  create, and asks. Declining changes nothing.
* It never merges: the factory has no such capability, and the end screen says the final review
  happens in GitLab.
"""

from __future__ import annotations

import shlex
import uuid
from dataclasses import dataclass
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from rich.text import Text

from gtaf_factory.cli.changes import changeset_from_run
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.gates import EscalationOutcome
from gtaf_factory.cli.local_copy_tracker import LocalCopyTracker
from gtaf_factory.cli.product import load_product
from gtaf_factory.cli.screens.changes import latest_changes
from gtaf_factory.cli.screens.failure import load_report
from gtaf_factory.cli.stage_resume_gate import ENGINEERING, RESUME
from gtaf_factory.cli.stages import (
    agent_final_message,
    ci_result,
    engineering_run,
    failing_checks,
    merge_request,
    review_report,
    story_criteria,
    tail_lines,
)
from gtaf_factory.cli.ui.changes import summary_line
from gtaf_factory.cli.ui.delivery_view import DeliveryView
from gtaf_factory.cli.ui.failure_card import render_failure_report
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.cli.ui.resume_refusal import render_resume_refusal
from gtaf_factory.cli.ui.stage_cards import (
    render_ci,
    render_end_screen,
    render_engineering,
    render_going_back,
    render_review,
)
from gtaf_factory.cli.ui.stream import StreamView
from gtaf_factory.cli.ui.tracker import PipelineTracker
from gtaf_factory.cli.watcher import WorkflowWatcher, poll
from gtaf_factory.cli.wiring import delivery_kwargs
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.engineering.delivery import DELIVERY_START
from gtaf_factory.integrations.gitlab.branch_policy import build_branch_name
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.ci.rerun import CiRerunRefusedError, check_ci_rerun, prepare_ci_rerun
from gtaf_factory.orchestrator.engineer.resume import (
    ResumeOverride,
    ResumeRefusedError,
    check_resumable,
    grant_resumes,
    has_engineering_run,
    resume_engineering,
)
from gtaf_factory.orchestrator.environment.install_proxy import ensure_for_install_commands
from gtaf_factory.orchestrator.graph.build import run_config
from gtaf_factory.orchestrator.stage_resume import (
    StageResumeRefusedError,
    check_stage_resume,
    prepare_stage_resume,
)
from gtaf_factory.orchestrator.transient import paused_stage

RECURSION_LIMIT = 60

#: Graph node -> the tracker stage it finishes.
NODE_STAGE = {
    "run_engineering": "engineering",
    "run_ci": "ci",
    "run_review": "review",
    "run_merge_request": "mr",
}


@dataclass(frozen=True)
class _ResumeChoice:
    """What a person decided about resuming, before the run starts (the resume records it)."""

    override: ResumeOverride | None = None
    #: Only CI is re-run, for the commit that was already pushed (no new engineering run).
    ci_only: bool = False
    #: The person chose to leave the workflow as it is.
    declined: bool = False
    #: The stage that failed runs again from where it stopped (review, pm or design), instead
    #: of a new engineering run (``gtaf_factory.orchestrator.stage_resume``).
    stage: str | None = None


class DeliveryRunner:
    def __init__(self, ctx: CliContext, driver: Any) -> None:
        self.ctx = ctx
        self._driver = driver
        self._mr_failure: dict[str, Any] | None = None
        #: Failure reports already printed in this session, so one failure is explained once.
        self._reported: set[tuple[Any, ...]] = set()
        #: Follows the pushed iterations into the workflow's local copy; None without the feature.
        self._copies: LocalCopyTracker | None = None

    # ----- entry ------------------------------------------------------------------------------

    def run(self, workflow_id: uuid.UUID, state: WorkflowState) -> bool:
        """Do what ``state`` calls for in the delivery half. True: the driver should look at the
        workflow again (for example it now waits for a human); False: stop here."""
        ctx = self.ctx
        if state is WorkflowState.HUMAN_INTERVENTION_REQUIRED:
            return ctx.decider.escalation(ctx, workflow_id) is EscalationOutcome.GRANTED
        if state is WorkflowState.FAILED:
            with ctx.session() as db:
                resumable = has_engineering_run(db, workflow_id)
            if not resumable:
                self._driver.finish(workflow_id)
                return False
        if ctx.options.local_fixture:
            self._local_fixture(state)
            return False
        ctx.delivery_config_check()
        if not ctx.decider.ci_checks(ctx, workflow_id):
            return False
        return self._execute(workflow_id, state)

    def _local_fixture(self, state: WorkflowState) -> None:
        self.ctx.console.print(
            f"{state.value}: ready for Engineering, CI, Review and a Draft MR. Nothing was started "
            "because this session works on a local fixture repository, which has no merge "
            "requests. Restart without --local-fixture to push to the configured GitLab project.",
            style="warn",
            markup=False,
        )

    # ----- the run ----------------------------------------------------------------------------

    def _planned_branch(self, db: Any, workflow_id: uuid.UUID, stack: Any) -> str:
        try:
            story = load_product(db, workflow_id).story
            return build_branch_name(
                str(story["story_id"]),
                str(story["title"]),
                stack.engine,
                workflow_id=str(workflow_id),
            )
        except Exception:  # noqa: BLE001 - the name is informational; the run validates it itself
            return f"{stack.engine.branch_prefix}<story id>-<title>"

    def _confirm_push(self, db: Any, workflow_id: uuid.UUID, stack: Any) -> bool:
        """Name what will be pushed and ask. When pushing is still off for this session (no
        ``--allow-push``), this one question is also the switch: a yes turns it on, a no changes
        nothing."""
        ctx = self.ctx
        enabled = ctx.options.allow_push
        base = stack.repository.base_branch or "the project's default branch"
        branch = self._planned_branch(db, workflow_id, stack)
        intro = (
            "This will push to the real remote.\n"
            if enabled
            else "Pushing is off for this session. Engineering, CI, Review and the Draft MR need a "
            "branch on the remote, so continuing means pushing to the real remote.\n"
        )
        ctx.console.print(
            Text.assemble(
                (intro, "warn"),
                ("  Project  ", "muted"),
                f"{stack.target_project}\n",
                ("  Branch   ", "muted"),
                f"{branch}\n",
                ("  Into     ", "muted"),
                f"{base} (as a Draft merge request; never merged by this tool)",
            )
        )
        question = (
            "Push and open a Draft MR?"
            if enabled
            else "Turn push on for this session, push, and open a Draft MR?"
        )
        if not ctx.decider.confirm_push(ctx, workflow_id, question):
            return False
        if not enabled:
            ctx.enable_push()
            ctx.console.print("Push is on for this session.", style="muted")
        return True

    def _execute(self, workflow_id: uuid.UUID, state: WorkflowState) -> bool:
        ctx = self.ctx
        tracker = PipelineTracker(ctx.glyphs)
        stream = StreamView(ctx.console, ctx.glyphs, plain=ctx.plain, title="Reviewer")
        view = DeliveryView(ctx.console, ctx.glyphs, tracker, stream, plain=ctx.plain)
        factory = ctx.delivery_factory
        if factory is None:
            raise RuntimeError("the delivery half is not wired in this session")

        with ctx.session() as db:
            # A workflow that cannot be resumed is refused here, before anything is asked, pushed
            # or fetched: a person should not confirm a push for a run that will be refused.
            choice = self._resumable(db, workflow_id, state, tracker)
            if choice is None:
                return False
            if choice.stage in ("pm", "design"):
                # Before delivery: return the workflow to that stage; the driver runs it next.
                prepare_stage_resume(
                    db, workflow_id, by=ctx.actor.actor_id, policy=ctx.policy_factory()
                )
                db.commit()
                return True
            stack = factory(db, progress=stream, **delivery_kwargs(ctx, db, workflow_id))
            if not self._confirm_push(db, workflow_id, stack):
                ctx.console.print("Not started. The workflow is unchanged.", style="muted")
                return False
            if not self._ensure_image(stack):
                ctx.console.print("Not started. The workflow is unchanged.", style="muted")
                return False
            if choice.ci_only:
                prepare_ci_rerun(db, workflow_id, by=ctx.actor.actor_id)
                db.commit()
            if choice.stage == "review":
                prepare_stage_resume(
                    db, workflow_id, by=ctx.actor.actor_id, policy=ctx.policy_factory()
                )
                db.commit()
            start = DELIVERY_START.get(state.value, "engineering")
            watcher: WorkflowWatcher | None = None
            if ctx.poll_session is not None:
                watcher = WorkflowWatcher(
                    workflow_id, ctx.poll_session, view.apply, ctx.policy_factory()
                )
            view.apply(poll(db, workflow_id, ctx.policy_factory()))
            guard = self._driver._guard(view)  # noqa: SLF001 - the driver owns Ctrl+C handling
            try:
                self._copies = self._local_copies(db, workflow_id, stack, view)
                with view, guard:
                    if watcher is not None:
                        watcher.start()
                    if choice.ci_only:
                        start = "ci"
                    elif choice.stage == "review":
                        start = "review"
                    elif state in (WorkflowState.ENGINEERING_RUNNING, WorkflowState.FAILED):
                        if not self._resume_engineering(db, workflow_id, stack, view, choice):
                            return False
                        start = "ci"
                    graph = stack.graph(InMemorySaver(), start)
                    config = run_config(str(workflow_id))
                    config["recursion_limit"] = RECURSION_LIMIT
                    for update in graph.stream(
                        {"workflow_id": str(workflow_id)}, config, stream_mode="updates"
                    ):
                        for node, data in update.items():
                            self._after_node(workflow_id, node, data or {}, view)
                    db.commit()
            finally:
                if watcher is not None:
                    watcher.stop()
                if self._copies is not None:
                    self._copies.close()
                    self._copies = None
        return self._after(workflow_id)

    def _local_copies(
        self, db: Any, workflow_id: uuid.UUID, stack: Any, view: DeliveryView
    ) -> LocalCopyTracker | None:
        """Prepare the workflow's local copy, when the session has the feature (fail open)."""
        factory = self.ctx.local_copies
        if factory is None:
            return None
        try:
            service = factory()
        except Exception:  # noqa: BLE001 - the feature must never stop a workflow
            return None
        if not service.enabled:
            return None
        tracker = LocalCopyTracker(self.ctx, service, workflow_id, stack.gitlab, view)
        tracker.start()
        return tracker

    def _resumable(
        self, db: Any, workflow_id: uuid.UUID, state: WorkflowState, tracker: PipelineTracker
    ) -> _ResumeChoice | None:
        """Ask, before anything is done, whether a failed engineering run may be resumed.

        A refusal a person can decide (a failure that asked for a human; the resume limit, which
        they can raise for this workflow) is put to them here, once each; anything else is
        explained with what to do next. Returns what they decided, or None when the workflow is
        not to be resumed (the explanation was printed).
        """
        ctx = self.ctx
        if state is not WorkflowState.FAILED:
            return _ResumeChoice()
        resumed = self._offer_stage_resume(db, workflow_id, tracker)
        if resumed is not None:
            return None if resumed.declined else resumed
        rerun = self._offer_ci_rerun(db, workflow_id, tracker)
        if rerun is not None:
            return None if rerun.declined else rerun
        override: ResumeOverride | None = None
        granted = False
        for _ in range(3):
            try:
                check_resumable(db, workflow_id, policy=ctx.policy_factory(), override=override)
                return _ResumeChoice(override)
            except ResumeRefusedError as exc:
                self._explain_failure(db, workflow_id, tracker)
                if exc.code == "escalated" and override is None:
                    decided = ctx.decider.resume_override(ctx, workflow_id, str(exc))
                    if decided is None:
                        ctx.console.print("Not resumed. The workflow is unchanged.", style="muted")
                        return None
                    override = decided
                    continue
                ctx.console.print(render_resume_refusal(workflow_id, exc, ctx.glyphs))
                if (
                    exc.code == "max_resumes"
                    and exc.budget
                    and exc.budget.raisable_by
                    and not granted
                ):
                    more = ctx.decider.resume_limit(ctx, workflow_id, exc.budget)
                    if more is None:
                        return None
                    additional, reason = more
                    grant_resumes(
                        db,
                        workflow_id,
                        additional=additional,
                        by=ctx.actor.actor_id,
                        reason=reason,
                        policy=ctx.policy_factory(),
                    )
                    db.commit()
                    granted = True
                    continue
                return None
        return None

    def _offer_stage_resume(
        self, db: Any, workflow_id: uuid.UUID, tracker: PipelineTracker
    ) -> _ResumeChoice | None:
        """The workflow failed in review, PM or Design: offer to run that stage again from where
        it stopped, instead of a new engineering run. None: not offered (another stage failed,
        or it may not be resumed: then the other ways are offered), or they chose engineering."""
        ctx = self.ctx
        try:
            plan = check_stage_resume(db, workflow_id, policy=ctx.policy_factory())
        except StageResumeRefusedError as exc:
            if exc.code not in ("other_stage", "not_failed", "workflow_not_found"):
                ctx.console.print(
                    f"The failed stage cannot be resumed: {exc}", style="warn", markup=False
                )
            return None
        self._explain_failure(db, workflow_id, tracker)
        choice = ctx.decider.stage_resume(
            ctx, workflow_id, plan, offer_engineering=plan.stage == "review"
        )
        if choice == RESUME:
            return _ResumeChoice(stage=plan.stage)
        if choice == ENGINEERING:
            return None
        return _ResumeChoice(declined=True)

    def _offer_ci_rerun(
        self, db: Any, workflow_id: uuid.UUID, tracker: PipelineTracker
    ) -> _ResumeChoice | None:
        """CI could not run, so the pushed commit was never checked: a person may run only CI again
        instead of the whole engineering run. None: not offered, or they chose engineering."""
        ctx = self.ctx
        try:
            plan = check_ci_rerun(db, workflow_id)
        except CiRerunRefusedError:
            return None
        self._explain_failure(db, workflow_id, tracker)
        why = f" Last error: {plan.last_error}" if plan.last_error else ""
        ctx.console.print(
            f"CI could not run for commit {plan.commit_sha[:7]} on {plan.branch}, so the code was "
            f"never checked.{why}",
            style="warn",
            markup=False,
        )
        choice = ctx.decider.ci_rerun(ctx, workflow_id, plan)
        if choice == "ci":
            ctx.console.print(
                f"Only CI runs again, for commit {plan.commit_sha[:7]}.",
                style="muted",
                markup=False,
            )
            return _ResumeChoice(ci_only=True)
        if choice == "engineering":
            return None
        ctx.console.print("Not now. The workflow is unchanged.", style="muted")
        return _ResumeChoice(declined=True)

    def _ensure_image(self, stack: Any) -> bool:
        """The stack's sandbox image exists (built after asking), or nothing needs it."""
        deps = getattr(stack, "deps", None)
        if deps is None:
            return True
        try:
            run_ids = deps.runner.policy.resolved_run_ids()
        except Exception:  # noqa: BLE001 - the ids only open up the cache volume
            run_ids = None
        if not self.ctx.decider.image(self.ctx, deps.sandbox_image, deps.docker_cli, run_ids):
            return False
        self._ensure_install_proxy(deps)
        return True

    def _ensure_install_proxy(self, deps: Any) -> None:
        """The install proxy allows the registries the repository's install checks fetch from
        (PyPI for a Python backend, npm for a frontend): added for it when missing, never asked.
        A failure is shown and does not stop the run; the install step then says what failed."""
        if getattr(deps, "docker_cli", None) is None:
            return
        repository = getattr(deps, "repository", None)
        steps = list(getattr(repository, "setup_steps", None) or [])
        commands = [shlex.join(s.command) for s in steps] or [
            shlex.join(c) for c in (getattr(repository, "setup_commands", None) or [])
        ]
        if not commands:
            return
        ctx = self.ctx
        with ctx.console.status("Checking that the install proxy allows the package registries..."):
            update = ensure_for_install_commands(commands)
        if update.changed:
            ctx.console.print(
                f"{ctx.glyphs.ok} The install proxy now also allows {', '.join(update.added)} "
                "(the proxy container was recreated with the longer list).",
                style="ok",
                markup=False,
            )
        elif not update.ok:
            ctx.console.print(
                f"{ctx.glyphs.failed} Could not open the install proxy to "
                f"{', '.join(update.needed)}: {update.problem}. The install step may fail.",
                style="warn",
                markup=False,
            )

    def _explain_failure(self, db: Any, workflow_id: uuid.UUID, tracker: PipelineTracker) -> None:
        """The phase bar with the failed stage marked, then the failure report (once)."""
        try:
            tracker.sync(WorkflowState.FAILED, failed_stage=poll(db, workflow_id).failed_stage)
            self.ctx.console.print(tracker.render())
        except Exception:  # noqa: BLE001 - the explanation that follows matters more than the bar
            pass
        self._show_failure(workflow_id)

    def _resume_engineering(
        self,
        db: Any,
        workflow_id: uuid.UUID,
        stack: Any,
        view: DeliveryView,
        choice: _ResumeChoice | None = None,
    ) -> bool:
        ctx = self.ctx
        view.announce(Text("Resuming the engineering run from its last checkpoint.", style="muted"))
        override = choice.override if choice is not None else None
        assume_dead = False
        result = None
        for _ in range(3):  # a refusal a person can override is put to them, once each
            try:
                result = resume_engineering(
                    workflow_id,
                    deps=stack.deps,
                    options=stack.options,
                    override=override,
                    assume_dead=assume_dead,
                )
                break
            except ResumeRefusedError as exc:
                # Only these two refusals are a person's to override: a failure that asked for a
                # human, and a run recorded as running that they know is dead.
                if exc.code == "escalated" and override is None:
                    gate = ctx.decider.resume_override
                elif exc.code == "run_in_progress" and not assume_dead:
                    gate = ctx.decider.dead_run
                    assume_dead = True
                else:
                    self._show_failure(workflow_id, view)
                    view.announce(render_resume_refusal(workflow_id, exc, ctx.glyphs))
                    return False
                view.pause()
                try:
                    decided = gate(ctx, workflow_id, str(exc))
                finally:
                    view.resume()
                if decided is None:
                    view.announce(Text("Not resumed. The workflow is unchanged.", style="muted"))
                    self._show_failure(workflow_id, view)
                    return False
                override = decided
        if result is None:
            return False
        db.commit()
        self._show_engineering(workflow_id, result.iteration, view)
        if self._copies is not None:
            self._copies.on_engineering(result.iteration)
        if result.status != "SUCCEEDED":
            ctx.console.print(
                f"{ctx.glyphs.failed} The resumed run failed.", style="err", markup=False
            )
            return False
        return True

    # ----- after each stage -------------------------------------------------------------------

    def _show_engineering(
        self, workflow_id: uuid.UUID, iteration: int | None, view: DeliveryView
    ) -> None:
        with self.ctx.session() as db:
            run = engineering_run(db, workflow_id, iteration)
            said = agent_final_message(db, workflow_id, run.get("run_id") if run else None)
        if run is not None:
            view.announce(render_engineering(run, self.ctx.glyphs, said))
            changes = changeset_from_run(run)
            if changes.files:
                short = str(workflow_id)[:8]
                view.announce(
                    summary_line(changes, self.ctx.glyphs, hint=f"/changes {short} to review")
                )
            if run.get("status") != "SUCCEEDED":
                self._show_failure(workflow_id, view)

    def _show_failure(self, workflow_id: uuid.UUID, view: DeliveryView | None = None) -> None:
        """Explain a failure in full (once): what was expected, what was found, why, what next.

        Never raises: a problem reading the report must not hide the failure it describes.
        """
        try:
            report = load_report(self.ctx, workflow_id)
        except Exception:  # noqa: BLE001 - the one-line failure message was already shown
            return
        if report is None:
            return
        key = (report.get("kind"), report.get("run_id"), report.get("iteration"))
        if key in self._reported:
            return
        self._reported.add(key)
        card = render_failure_report(report, self.ctx.glyphs)
        if view is not None:
            view.announce(card)
        else:
            self.ctx.console.print(card)

    def _after_node(
        self, workflow_id: uuid.UUID, node: str, data: dict[str, Any], view: DeliveryView
    ) -> None:
        ctx = self.ctx
        g = ctx.glyphs
        if node == "run_engineering":
            view.stage_log("engineering")
            self._show_engineering(workflow_id, data.get("engineering_iteration"), view)
            if self._copies is not None:
                self._copies.on_engineering(data.get("engineering_iteration"))
            if data.get("engineering_outcome") == "escalated":
                view.announce(
                    Text("The iteration limit is reached: a human must decide.", style="warn")
                )
        elif node == "run_ci":
            view.stage_log("ci")
            with ctx.session() as db:
                ci = ci_result(db, workflow_id, data.get("ci_iteration"))
            if ci is not None:
                view.announce(render_ci(ci, g))
                self._offer_failure_output(ci, view)
        elif node == "run_review":
            view.stage_log("review")
            with ctx.session() as db:
                review = review_report(db, workflow_id, None)
                criteria = story_criteria(db, workflow_id)
                snapshot = poll(db, workflow_id, ctx.policy_factory())
            if review is not None:
                view.announce(render_review(review, g, criteria))
            if data.get("review_outcome") == "changes_required":
                view.announce(
                    render_going_back(max(snapshot.loop_position - 1, 1), snapshot.allowed, g)
                )
        elif node == "run_merge_request":
            if data.get("merge_request_outcome") == "failed":
                self._mr_failure = {
                    "category": data.get("merge_request_error_category"),
                    "retryable": data.get("merge_request_retryable"),
                }
        stage = NODE_STAGE.get(node)
        if stage is not None:
            state = self._driver.read_state(workflow_id)
            view.tracker.sync(state)

    def _offer_failure_output(self, ci: dict[str, Any], view: DeliveryView) -> None:
        """Failing output is shown on request, never dumped."""
        ctx = self.ctx
        failures = failing_checks(ci)
        if not failures or not ctx.prompter.interactive:
            return
        view.pause()
        try:
            while True:
                options = [
                    Option(str(i), f"Show output of {name}") for i, (name, _) in enumerate(failures)
                ]
                options.append(Option("go", "Continue"))
                try:
                    choice = ctx.prompter.select(
                        "Some checks failed", options, default=len(options) - 1
                    )
                except KeyboardInterrupt:
                    return
                if choice == "go" or choice.startswith("/"):
                    return
                name, output = failures[int(choice)]
                ctx.console.print(Text(f"{name}", style="key"))
                ctx.console.print(Text(tail_lines(output)), markup=False)
        finally:
            view.resume()

    # ----- how it ended -----------------------------------------------------------------------

    def _after(self, workflow_id: uuid.UUID) -> bool:
        ctx = self.ctx
        state = self._driver.read_state(workflow_id)
        if state in (WorkflowState.AWAITING_HUMAN_REVIEW, WorkflowState.DRAFT_MR_CREATED):
            with ctx.session() as db:
                mr = merge_request(db, workflow_id)
            if mr is not None:
                ctx.console.print(render_end_screen(mr, state.value, ctx.glyphs))
            changes = latest_changes(ctx, workflow_id)
            if changes is not None:
                short = str(workflow_id)[:8]
                ctx.console.print(
                    summary_line(changes, ctx.glyphs, hint=f"/changes {short} to review")
                )
            self._driver.finish(workflow_id)
            return False
        if state in (
            WorkflowState.HUMAN_INTERVENTION_REQUIRED,
            WorkflowState.AWAITING_CHANGE_APPROVAL,  # the driver shows the risky-change gate
        ):
            return True
        if state is WorkflowState.REVIEW_PASSED and self._mr_failure is not None:
            retry = "it can be retried" if self._mr_failure.get("retryable") else "check the cause"
            ctx.console.print(
                f"The review passed but the Draft MR could not be created "
                f"[{self._mr_failure.get('category')}]; {retry}. Resume the workflow to try again.",
                style="err",
                markup=False,
            )
            return False
        if state is WorkflowState.FAILED:
            self._show_failure(workflow_id)
            self._driver.finish(workflow_id)
            return False
        if state in (WorkflowState.REVIEW_RUNNING, WorkflowState.CI_RUNNING):
            # A stage that paused on a temporary failure (GitLab or the network unreachable):
            # explain it and offer to run it again now; True goes round again from this state.
            with ctx.session() as db:
                paused = paused_stage(db, workflow_id) is not None
            if paused:
                return self._driver.offer_retry_after_pause(workflow_id)
        if state is WorkflowState.READY_FOR_IMPLEMENTATION and self._explain_refusal(workflow_id):
            return False
        ctx.console.print(
            f"Stopped at {state.value}; resume the workflow to go on.", style="warn", markup=False
        )
        return False

    def _explain_refusal(self, workflow_id: uuid.UUID) -> bool:
        """A run refused before it changed anything leaves the state as it was and stores no run
        record, only an audit event; say why it did not start instead of only offering to resume.
        True when the reason was shown."""
        try:
            with self.ctx.session() as db:
                events = AuditService(db).list_for_workflow(workflow_id)
        except Exception:  # noqa: BLE001 - never hide the outcome behind a read problem
            return False
        refusals = [
            e
            for e in events
            if e.event_type is AuditEventType.FAILURE
            and (e.event_metadata or {}).get("event") == "preflight_failed"
        ]
        if not refusals:
            return False
        message = str((refusals[-1].event_metadata or {}).get("message") or "no reason recorded")
        self.ctx.console.print(
            f"{self.ctx.glyphs.failed} Engineering did not start: {message}",
            style="err",
            markup=False,
        )
        self.ctx.console.print(
            "Nothing was changed; the workflow is still ready for implementation. "
            "Fix the cause, then start it again.",
            style="muted",
            markup=False,
        )
        return True
