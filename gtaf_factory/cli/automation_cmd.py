"""``factory automation``: full automation from the command line (the same as the menu screen).

``status``         what it is doing: on/off, the service, today's spend, repositories, open tasks
``on`` / ``off``   the switch (``on`` asks for confirmation and records who turned it on)
``log``            the automatic decisions, newest first (all, or one workflow's)
``tasks``          the backlog tasks it took and how each ended
``limits``         show the limits, or change one (``limits daily_budget_usd 20``)
``enable-repo`` / ``disable-repo``  allow or stop automation for one repository
``link-backlog``   create or adopt a repository's ClickUp "Backlog" list and remember it
``serve``          run the automation service (what the systemd unit starts)
"""

from __future__ import annotations

import typer

from gtaf_factory.cli.context import default_session

automation_app = typer.Typer(
    help="Full automation: take ClickUp backlog tasks to Draft MRs without asking.",
    no_args_is_help=True,
)


def register(app: typer.Typer) -> None:
    app.add_typer(automation_app, name="automation")


def _actor(raw: str | None) -> str:
    from gtaf_factory.cli.identity import ActorError, check_actor

    try:
        return check_actor(raw)
    except ActorError as exc:
        typer.echo(f"factory: {exc}. Pass your own name with --actor.", err=True)
        raise typer.Exit(2) from None


def _find_repo(db, label: str):  # noqa: ANN001, ANN202
    from gtaf_factory.automation import switch

    matches = [
        r
        for r in switch.repos(db)
        if label in (r.label, r.project_path, str(r.connection_id))
        or str(r.connection_id).startswith(label)
    ]
    if len(matches) != 1:
        typer.echo(f"No single repository connection matches {label!r}.", err=True)
        raise typer.Exit(2)
    return matches[0]


@automation_app.command("status")
def status() -> None:
    """Show whether full automation is on and what the service is doing."""
    from gtaf_factory.automation import report

    with default_session() as db:
        for line in report.status_lines(report.status(db)):
            typer.echo(line)


@automation_app.command("on")
def turn_on(
    actor: str = typer.Option(..., "--actor", help="Your own name; decisions are taken for you."),
) -> None:
    """Turn full automation on (asks first)."""
    from gtaf_factory.automation import switch
    from gtaf_factory.cli.screens.automation import WHAT_IT_DECIDES, WHAT_IT_NEVER_DOES

    who = _actor(actor)
    typer.echo("While full automation is on, the factory will, without asking:")
    for item in WHAT_IT_DECIDES:
        typer.echo(f"  - {item}")
    typer.echo("It never will:")
    for item in WHAT_IT_NEVER_DOES:
        typer.echo(f"  - {item}")
    if not typer.confirm(f"Turn full automation on, on behalf of {who}?", default=False):
        typer.echo("Nothing changed.")
        raise typer.Exit(1)
    try:
        with default_session() as db:
            session = switch.enable(db, actor=who)
            db.commit()
            session_id = session.session_id
    except switch.AutomationSwitchError as exc:
        typer.echo(f"factory: {exc}", err=True)
        raise typer.Exit(1) from None
    typer.echo(f"Full automation is ON (session {str(session_id)[:8]}).")


@automation_app.command("off")
def turn_off(
    actor: str = typer.Option(..., "--actor", help="Your own name."),
    reason: str = typer.Option("turned off from the command line", "--reason"),
) -> None:
    """Turn full automation off. A running task stops after its current step."""
    from gtaf_factory.automation import switch

    who = _actor(actor)
    with default_session() as db:
        was_on = switch.disable(db, actor=who, reason=reason)
        db.commit()
    typer.echo("Full automation is OFF." if was_on else "Full automation was already off.")


@automation_app.command("log")
def log(
    workflow: str = typer.Argument(None, help="A workflow id or prefix; default: all."),
    limit: int = typer.Option(50, "--limit"),
) -> None:
    """The decisions full automation took on a person's behalf, newest first."""
    from gtaf_factory.automation import report
    from gtaf_factory.automation.decider import automatic_decisions
    from gtaf_factory.cli.queries import find_workflow

    with default_session() as db:
        workflow_id = None
        if workflow:
            found = find_workflow(db, workflow)
            if found is None:
                typer.echo(f"No single workflow matches {workflow!r}.", err=True)
                raise typer.Exit(2)
            workflow_id = found.workflow_id
        events = automatic_decisions(db, workflow_id, limit=limit)
        if not events:
            typer.echo("No automatic decision recorded.")
        for event in events:
            typer.echo(report.decision_line(event))
            evidence = (event.event_metadata or {}).get("evidence")
            if workflow_id is not None and evidence:
                typer.echo(f"    evidence: {evidence}")


@automation_app.command("tasks")
def tasks() -> None:
    """The ClickUp backlog tasks full automation took, newest first."""
    from gtaf_factory.automation import report

    with default_session() as db:
        rows = report.status(db).recent_tasks
        if not rows:
            typer.echo("No backlog task taken yet.")
        for task in rows:
            typer.echo(report.task_line(task))


@automation_app.command("limits")
def limits(
    name: str = typer.Argument(None, help="The limit to change (see the list)."),
    value: str = typer.Argument(None, help="Its new value."),
    actor: str = typer.Option(None, "--actor", help="Your own name (needed to change one)."),
) -> None:
    """Show the limits, or change one."""
    from gtaf_factory.automation import switch
    from gtaf_factory.automation.limits import EDITABLE

    with default_session() as db:
        if name is None:
            current = switch.current_limits(db).as_dict()
            for key, (label, *_rest) in EDITABLE.items():
                typer.echo(f"{key:<32} {current[key]:<8g} {label}")
            return
        if value is None:
            typer.echo("Give the new value too.", err=True)
            raise typer.Exit(2)
        who = _actor(actor)
        try:
            switch.set_limit(db, actor=who, name=name, value=value)
            db.commit()
        except (ValueError, switch.AutomationSwitchError) as exc:
            typer.echo(f"factory: {exc}", err=True)
            raise typer.Exit(2) from None
    typer.echo(f"{name} = {value}")


def _set_repo(label: str, actor: str, enabled: bool) -> None:
    from gtaf_factory.automation import switch

    who = _actor(actor)
    with default_session() as db:
        repo = _find_repo(db, label)
        try:
            switch.set_repo_enabled(
                db, actor=who, connection_id=repo.connection_id, enabled=enabled
            )
            db.commit()
        except switch.AutomationSwitchError as exc:
            typer.echo(f"factory: {exc}", err=True)
            raise typer.Exit(1) from None
    typer.echo(f"{repo.label}: automation {'enabled' if enabled else 'off'}.")


def _one_or_all(repo: str | None, every: bool) -> None:
    if every == (repo is not None):
        typer.echo("Name one repository, or pass --all.", err=True)
        raise typer.Exit(2)


@automation_app.command("enable-repo")
def enable_repo(
    repo: str = typer.Argument(None, help="The connection's label, project path or id."),
    actor: str = typer.Option(..., "--actor", help="Your own name."),
    every: bool = typer.Option(
        False,
        "--all",
        help="Every connected repository: enable automation and link its ClickUp backlog list.",
    ),
) -> None:
    """Allow full automation to take this repository's backlog tasks (or every repository's)."""
    _one_or_all(repo, every)
    if not every:
        _set_repo(repo, actor, True)
        return
    from gtaf_factory.automation import setup as repo_setup
    from gtaf_factory.automation import switch

    try:
        results = repo_setup.set_up_all(default_session, actor=_actor(actor))
    except switch.AutomationSwitchError as exc:
        typer.echo(f"factory: {exc}", err=True)
        raise typer.Exit(1) from None
    for result in results:
        typer.echo(repo_setup.describe(result))
    done = sum(r.ok for r in results)
    typer.echo(f"{done} of {len(results)} repositories set up.")
    if done < len(results):
        raise typer.Exit(1)


@automation_app.command("disable-repo")
def disable_repo(
    repo: str = typer.Argument(None, help="The connection's label, project path or id."),
    actor: str = typer.Option(..., "--actor", help="Your own name."),
    every: bool = typer.Option(False, "--all", help="Every repository where it is enabled."),
) -> None:
    """Stop full automation from taking this repository's backlog tasks (or any repository's)."""
    _one_or_all(repo, every)
    if not every:
        _set_repo(repo, actor, False)
        return
    from gtaf_factory.automation import setup as repo_setup
    from gtaf_factory.automation import switch

    try:
        stopped = repo_setup.stop_all(default_session, actor=_actor(actor))
    except switch.AutomationSwitchError as exc:
        typer.echo(f"factory: {exc}", err=True)
        raise typer.Exit(1) from None
    typer.echo("Automation stopped on: " + (", ".join(stopped) or "none"))


@automation_app.command("link-backlog")
def link_backlog(
    repo: str = typer.Argument(..., help="The connection's label, project path or id."),
    list_id: str = typer.Option(
        None, "--list-id", help="Use this existing ClickUp list instead of 'Backlog'."
    ),
    create: bool = typer.Option(
        True, "--create/--no-create", help="Create the 'Backlog' list when there is none."
    ),
) -> None:
    """Create or adopt the repository's ClickUp 'Backlog' list (the only list automation reads)."""
    from gtaf_factory.automation.intake import BacklogLinkError, link_backlog_list

    with default_session() as db:
        found = _find_repo(db, repo)
        try:
            linked = link_backlog_list(db, found.connection_id, create=create, list_id=list_id)
            db.commit()
        except BacklogLinkError as exc:
            typer.echo(f"factory: {exc}", err=True)
            raise typer.Exit(1) from None
    typer.echo(f"Backlog list linked: {linked.name} ({linked.list_id}) {linked.url or ''}")
    if linked.missing_statuses:
        typer.echo(
            "Add these statuses to the list in ClickUp (List settings > Statuses): "
            + ", ".join(linked.missing_statuses)
        )


@automation_app.command("serve")
def serve(
    once: bool = typer.Option(False, "--once", help="One pass of the loop, then exit (tests)."),
    runner_id: str = typer.Option(None, "--runner-id", help="Name of this service instance."),
) -> None:
    """Run the automation service in the foreground (the systemd unit runs this)."""
    from gtaf_factory.automation.service import run_service

    raise typer.Exit(run_service(once=once, runner_id=runner_id))


__all__ = ["automation_app", "register"]
