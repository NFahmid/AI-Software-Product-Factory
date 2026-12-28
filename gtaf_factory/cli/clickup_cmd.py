"""``factory clickup``: check the ClickUp setup and re-send workflows.

``factory clickup check``  reads (never writes) ClickUp: is the token good, is the folder the right
                           one, which statuses does it offer, which statuses should be added.
``factory clickup sync``   sends one workflow (or all of them, after asking) to ClickUp now.
"""

from __future__ import annotations

import uuid

import typer

from gtaf_factory.integrations.clickup.client import ClickUpClient, ClickUpError
from gtaf_factory.integrations.clickup.config import load_settings
from gtaf_factory.integrations.clickup.render import STATUS_CHOICES

clickup_app = typer.Typer(
    help="Check the ClickUp setup and re-send workflows to ClickUp.", no_args_is_help=True
)

# The one status name to create for each group; the others in STATUS_CHOICES are fallbacks.
RECOMMENDED = {group: names[0] for group, names in STATUS_CHOICES.items()}


def register(app: typer.Typer) -> None:
    app.add_typer(clickup_app, name="clickup")


@clickup_app.command("check")
def check() -> None:
    """Check the ClickUp token and folder. Reads only; changes nothing in ClickUp."""
    settings = load_settings()
    if not settings.token:
        typer.echo(
            "CLICKUP_API_TOKEN is not set. In ClickUp: avatar (top right) > Settings > ClickUp API > "
            "Generate, then add CLICKUP_API_TOKEN=pk_... to the factory's settings file (.env)."
        )
        raise typer.Exit(1)
    if not settings.clickup_root_folder_id:
        typer.echo(
            "CLICKUP_ROOT_FOLDER_ID is not set. Use the number in the folder's ClickUp address "
            "(.../f/9012345678901234) and add CLICKUP_ROOT_FOLDER_ID=<number> to the settings file."
        )
        raise typer.Exit(1)
    client = ClickUpClient(settings)
    try:
        folder = client.get_root()
    except ClickUpError as exc:
        typer.echo(f"ClickUp said no: {exc}")
        raise typer.Exit(1) from None
    finally:
        client.close()
    typer.echo(f"Folder found: {folder.get('name')!r} (id {client.root_folder_id}).")
    lists = [x.get("name") for x in folder.get("lists") or [] if isinstance(x, dict)]
    typer.echo(f"Lists in it now: {', '.join(map(str, lists)) if lists else 'none yet'}.")
    available = [
        str(s.get("status")).lower() for s in folder.get("statuses") or [] if isinstance(s, dict)
    ]
    typer.echo(f"Statuses the folder offers: {', '.join(available) if available else 'unknown'}.")
    typer.echo("")
    typer.echo("How workflow stages will show as a ClickUp status:")
    for group, choices in STATUS_CHOICES.items():
        used = next((c for c in choices if c in available), None)
        mark = f"uses '{used}'" if used else "no matching status: the status is left alone"
        suggestion = "" if used == choices[0] else f"  (add '{RECOMMENDED[group]}' to use it)"
        typer.echo(f"  {group:<12} {mark}{suggestion}")
    typer.echo("")
    typer.echo(
        "Everything still works without the extra statuses; the exact stage is always written "
        "in the task's description."
    )


@clickup_app.command("sync")
def sync(
    workflow_id: str = typer.Argument(None, help="The workflow's id. Leave out with --all."),
    all_: bool = typer.Option(False, "--all", help="Send every workflow (asks first)."),
) -> None:
    """Send workflows to ClickUp now (creating their tasks if they have none)."""
    from sqlalchemy import select

    from gtaf_factory.database.models.workflow import Workflow
    from gtaf_factory.database.session import SessionLocal
    from gtaf_factory.integrations.clickup.hooks import sync_workflow_now

    settings = load_settings()
    if not settings.enabled:
        typer.echo("ClickUp is not set up (CLICKUP_API_TOKEN and CLICKUP_ROOT_FOLDER_ID).")
        raise typer.Exit(1)
    if (workflow_id is None) == (not all_):
        typer.echo("Give one workflow id, or --all.")
        raise typer.Exit(2)
    if all_:
        with SessionLocal() as db:
            ids = list(db.scalars(select(Workflow.workflow_id).order_by(Workflow.created_at)))
        if not typer.confirm(f"Create or update ClickUp tasks for all {len(ids)} workflows?"):
            raise typer.Exit(0)
    else:
        try:
            ids = [uuid.UUID(workflow_id)]
        except ValueError:
            typer.echo("That is not a workflow id.")
            raise typer.Exit(2) from None
    failures = 0
    for wid in ids:
        try:
            result = sync_workflow_now(wid, settings)
        except ClickUpError as exc:
            failures += 1
            typer.echo(f"{wid}: {exc}")
            continue
        typer.echo(f"{wid}: {result.outcome}{' ' + result.task_url if result.task_url else ''}")
    raise typer.Exit(1 if failures else 0)
