"""Main menu → Full automation: the switch, what the service is doing, and every automatic decision.

Turning automation on is a person's decision, taken here with one confirmation that lists what the
factory will then decide by itself. From then on the automation service takes the ClickUp backlog
tasks marked ready and runs each to a Draft MR without asking anyone; this screen only shows and
switches. Manual workflows (New workflow, Resume) are unchanged and still ask a person.
"""

from __future__ import annotations

from rich.text import Text

from gtaf_factory.automation import report, switch
from gtaf_factory.automation import setup as repo_setup
from gtaf_factory.automation.decider import automatic_decisions
from gtaf_factory.automation.limits import EDITABLE, AutomationLimits
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.ui.prompts import Option

#: What the confirmation lists (the decisions a person gives away by turning automation on).
WHAT_IT_DECIDES = (
    "approve the PM agent's user stories",
    "approve the design (also when it would wait for a person)",
    "approve risky change sets (flagged in the MR for the reviewer)",
    "grant extra engineering runs once when the correction loop is used up, then end the task",
    "retry temporary failures and resume failed stages and engineering runs",
    "raise a task's cost cap up to the per-task limit",
    "push a new branch and open a Draft MR",
)
WHAT_IT_NEVER_DOES = (
    "merge, approve or un-draft a merge request",
    "push to an existing branch",
    "work on a repository you did not enable, or on a workflow a person started",
)


def automation_enabled(ctx: CliContext) -> bool:
    """For the menu badge; False when the database cannot be read."""
    try:
        with ctx.session() as db:
            return switch.is_on(db)
    except Exception:  # noqa: BLE001 - a badge never breaks the menu
        return False


def automation_screen(ctx: CliContext) -> None:
    """The Automation hub: loops until the person goes back."""
    while True:
        ctx.clear_screen()
        with ctx.session() as db:
            current = report.status(db)
            lines = report.status_lines(current)
        ctx.console.print(Text("Full automation", style="title"))
        for line in lines:
            ctx.console.print(line, markup=False, highlight=False)
        ctx.console.print("")
        toggle = (
            Option("off", "Turn full automation OFF", "stop taking backlog tasks")
            if current.enabled
            else Option("on", "Turn full automation ON", "take ClickUp backlog tasks by itself")
        )
        options = [
            toggle,
            Option(
                "log", "Automatic decisions", "every decision taken on your behalf, newest first"
            ),
            Option("tasks", "Backlog tasks", "what was taken, and how each ended"),
            Option("repos", "Repositories", "enable or stop a repository; link its backlog list"),
            Option("limits", "Limits", "budgets, extra runs, open MRs, fail-safe"),
            Option("back", "Back"),
        ]
        try:
            choice = ctx.prompter.select("Automation", options, default=len(options) - 1)
        except KeyboardInterrupt:
            return
        if choice == "back" or choice.startswith("/"):
            return
        if choice == "on":
            _turn_on(ctx)
        elif choice == "off":
            _turn_off(ctx)
        elif choice == "log":
            _show_log(ctx)
        elif choice == "tasks":
            _show_tasks(ctx)
        elif choice == "repos":
            _repos(ctx)
        elif choice == "limits":
            _limits(ctx)
        _pause(ctx)


def _pause(ctx: CliContext) -> None:
    if ctx.prompter.interactive:
        try:
            ctx.prompter.text("Enter to continue", commands=False)
        except (KeyboardInterrupt, EOFError):
            pass


def _turn_on(ctx: CliContext) -> None:
    with ctx.session() as db:
        limits = switch.current_limits(db)
        ready = switch.ready_repos(db)
    if not ready:
        ctx.console.print(
            "No repository is ready: enable one under Repositories and link its ClickUp backlog "
            "list first.",
            style="warn",
            markup=False,
        )
        return
    ctx.console.print(Text("While full automation is on, the factory will, without asking:"))
    for item in WHAT_IT_DECIDES:
        ctx.console.print(f"  - {item}", markup=False)
    ctx.console.print(Text("It never will:"))
    for item in WHAT_IT_NEVER_DOES:
        ctx.console.print(f"  - {item}", markup=False)
    ctx.console.print(
        f"Limits: ${limits.max_cost_per_task_usd:.2f} per task, ${limits.daily_budget_usd:.2f} "
        f"per day, {limits.max_tasks_per_day} tasks per day, {_open_mr_limit(limits)}, "
        f"{limits.max_extra_iterations} extra engineering runs. "
        f"{limits.failsafe_consecutive_failures} failed tasks in a row turn it off again.",
        markup=False,
    )
    ctx.console.print(
        "Repositories: " + ", ".join(r.label for r in ready),
        markup=False,
    )
    ctx.console.print(
        f"Every decision is recorded on the workflow's audit trail as taken on behalf of "
        f"{ctx.actor.actor_id}.",
        style="muted",
        markup=False,
    )
    try:
        if not ctx.prompter.confirm("Turn full automation on?"):
            ctx.console.print("Nothing changed.", style="muted")
            return
    except KeyboardInterrupt:
        return
    try:
        with ctx.session() as db:
            session = switch.enable(db, actor=ctx.actor.actor_id)
            db.commit()
            alive = report.status(db).service_alive
    except switch.AutomationSwitchError as exc:
        ctx.console.print(str(exc), style="err", markup=False)
        return
    ctx.console.print(
        f"{ctx.glyphs.ok} Full automation is ON (session {str(session.session_id)[:8]}).",
        style="ok",
        markup=False,
    )
    if not alive:
        ctx.console.print(
            "The automation service is not running, so nothing will be taken yet. Start it on the "
            "server: sudo systemctl start gtaf-factory-automation (or factory automation serve).",
            style="warn",
            markup=False,
        )


def _open_mr_limit(limits: AutomationLimits) -> str:
    cap = limits.max_open_mrs_per_repo
    return f"{cap} open Draft MRs per repository" if cap else "no limit on open Draft MRs"


def _turn_off(ctx: CliContext) -> None:
    try:
        if not ctx.prompter.confirm(
            "Turn full automation off? A running task stops after its step."
        ):
            return
    except KeyboardInterrupt:
        return
    with ctx.session() as db:
        switch.disable(db, actor=ctx.actor.actor_id, reason="turned off in the menu")
        db.commit()
    ctx.console.print(
        f"{ctx.glyphs.ok} Full automation is OFF. Workflows it started stay as they are and can "
        "be resumed by hand from Workflows.",
        style="ok",
        markup=False,
    )


def _show_log(ctx: CliContext) -> None:
    with ctx.session() as db:
        events = automatic_decisions(db, limit=60)
        lines = [report.decision_line(e) for e in events]
    if not lines:
        ctx.console.print("No automatic decision has been taken yet.", style="muted")
        return
    for line in lines:
        ctx.console.print(line, markup=False, highlight=False)
    ctx.console.print(
        "Per workflow: open it under Workflows → trace, or run: factory automation log <id>",
        style="muted",
        markup=False,
    )


def _show_tasks(ctx: CliContext) -> None:
    with ctx.session() as db:
        lines = [report.task_line(t) for t in report.status(db).recent_tasks]
    if not lines:
        ctx.console.print("No backlog task has been taken yet.", style="muted")
        return
    for line in lines:
        ctx.console.print(line, markup=False, highlight=False)


def _repos(ctx: CliContext) -> None:
    with ctx.session() as db:
        repos = switch.repos(db)
    if not repos:
        ctx.console.print("No repository is connected (Workspace → Repositories).", style="warn")
        return
    options = [
        Option(
            str(r.connection_id),
            r.label,
            ("enabled" if r.enabled else "off")
            + (" · backlog linked" if r.backlog_list_id else " · no backlog list"),
        )
        for r in repos
    ]
    options = [
        Option(
            "all",
            "All repositories",
            "enable automation and link the backlog list for every connected repository",
        ),
        *options,
    ]
    if any(r.enabled for r in repos):
        options.append(Option("stop-all", "Stop automation on all repositories"))
    options.append(Option("back", "Back"))
    try:
        choice = ctx.prompter.select("Which repository?", options, default=len(options) - 1)
    except KeyboardInterrupt:
        return
    if choice == "all":
        _set_up_all(ctx)
        return
    if choice == "stop-all":
        try:
            stopped = repo_setup.stop_all(ctx.session, actor=ctx.actor.actor_id)
        except switch.AutomationSwitchError as exc:
            ctx.console.print(str(exc), style="err", markup=False)
            return
        ctx.console.print("Automation stopped on: " + (", ".join(stopped) or "none"), markup=False)
        return
    repo = next((r for r in repos if str(r.connection_id) == choice), None)
    if repo is None:
        return
    actions = [
        Option("toggle", "Stop automation here" if repo.enabled else "Enable automation here"),
        Option("link", "Link its ClickUp backlog list", "create or adopt the list 'Backlog'"),
        Option("back", "Back"),
    ]
    try:
        action = ctx.prompter.select(repo.label, actions, default=len(actions) - 1)
    except KeyboardInterrupt:
        return
    if action == "toggle":
        try:
            with ctx.session() as db:
                switch.set_repo_enabled(
                    db,
                    actor=ctx.actor.actor_id,
                    connection_id=repo.connection_id,
                    enabled=not repo.enabled,
                )
                db.commit()
        except switch.AutomationSwitchError as exc:
            ctx.console.print(str(exc), style="err", markup=False)
            return
        ctx.console.print(
            f"{repo.label}: automation {'off' if repo.enabled else 'enabled'}.", markup=False
        )
    elif action == "link":
        from gtaf_factory.automation.intake import BacklogLinkError, link_backlog_list

        try:
            with ctx.session() as db:
                linked = link_backlog_list(db, repo.connection_id, create=True)
                db.commit()
        except BacklogLinkError as exc:
            ctx.console.print(str(exc), style="err", markup=False)
            return
        ctx.console.print(
            f"{ctx.glyphs.ok} Backlog list linked: {linked.name} ({linked.list_id})"
            + (f" {linked.url}" if linked.url else ""),
            style="ok",
            markup=False,
        )
        if linked.missing_statuses:
            ctx.console.print(
                "Add these statuses to the list in ClickUp (List settings > Statuses): "
                + ", ".join(linked.missing_statuses),
                style="warn",
                markup=False,
            )


def _set_up_all(ctx: CliContext) -> None:
    """Enable automation and link the backlog list on every connected repository."""
    ctx.console.print("Setting up every connected repository...", style="muted")
    try:
        results = repo_setup.set_up_all(ctx.session, actor=ctx.actor.actor_id)
    except switch.AutomationSwitchError as exc:
        ctx.console.print(str(exc), style="err", markup=False)
        return
    for result in results:
        glyph = ctx.glyphs.ok if result.ok else ctx.glyphs.failed
        ctx.console.print(
            f"{glyph} {repo_setup.describe(result)}",
            style="ok" if result.ok else "warn",
            markup=False,
        )
    done = sum(r.ok for r in results)
    ctx.console.print(f"{done} of {len(results)} repositories set up.", markup=False)


def _limits(ctx: CliContext) -> None:
    with ctx.session() as db:
        limits = switch.current_limits(db).as_dict()
    options = [
        Option(name, label, f"now {limits[name]:g}") for name, (label, *_rest) in EDITABLE.items()
    ]
    options.append(Option("back", "Back"))
    try:
        choice = ctx.prompter.select("Change which limit?", options, default=len(options) - 1)
    except KeyboardInterrupt:
        return
    if choice not in EDITABLE:
        return
    label, _kind, low, high = EDITABLE[choice]
    try:
        raw = ctx.prompter.text(f"{label} ({low:g}-{high:g})", commands=False).strip()
    except KeyboardInterrupt:
        return
    if not raw:
        return
    try:
        with ctx.session() as db:
            switch.set_limit(db, actor=ctx.actor.actor_id, name=choice, value=raw)
            db.commit()
    except (ValueError, switch.AutomationSwitchError) as exc:
        ctx.console.print(str(exc), style="err", markup=False)
        return
    ctx.console.print(f"{ctx.glyphs.ok} {label}: {raw}", style="ok", markup=False)


__all__ = ["WHAT_IT_DECIDES", "WHAT_IT_NEVER_DOES", "automation_enabled", "automation_screen"]
