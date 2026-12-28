"""Choosing the repository to work on, connecting another one, and managing credentials.

* ``choose_target``: at start-up, the ``.env`` repository or a saved connection (or a new one).
* ``connect_repository``: the wizard. Every token is read with ``Prompter.secret`` (hidden, never in
  any history), checked against GitLab read-only before anything is kept, and only then saved to
  the OS credential store if the person agrees.
* ``ensure_workflow_credentials``: before a workflow on a saved connection runs, its credentials
  must be available (OS store, or typed again now and re-checked against the same project).
* ``repositories_menu`` / ``env_defaults_menu``: the Settings screens.

Nothing on these screens prints a secret: tokens are shown as "saved" / "set" / "not set" only.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import SecretStr, ValidationError
from rich.table import Table
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.env_file import EDITABLE, EnvFileError, apply, describe, editable
from gtaf_factory.cli.errors import describe_error
from gtaf_factory.cli.settings import read_config, write_config
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.cli.ui.screen import begin_screen
from gtaf_factory.database.config import Settings
from gtaf_factory.database.config import settings as app_settings
from gtaf_factory.database.models.repo_connection import RepoConnection
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.factory_common.home import env_file_path
from gtaf_factory.factory_common.redaction import scrub
from gtaf_factory.factory_common.secret_store import SecretKind, SecretStoreError
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.errors import RepositoryNotFoundError
from gtaf_factory.orchestrator.repo_connections.models import RepoCredentials, RepoTarget
from gtaf_factory.orchestrator.repo_connections.service import (
    MissingCredentialsError,
    NewConnection,
    RepoConnectionError,
    target_of,
)

#: The saved connection a machine starts on (a connection id; never a secret).
CONFIG_DEFAULT_CONNECTION = "default_connection"
LABEL_MAX = 100


class Cancelled(Exception):
    """The person backed out."""


def env_path() -> Path:
    """The ``.env`` the settings are read from (pydantic-settings reads it from the cwd)."""
    return env_file_path().resolve()


# ----- small helpers --------------------------------------------------------------------------


def _say(ctx: CliContext, text: str, style: str = "muted") -> None:
    ctx.console.print(text, style=style, markup=False)


def _ask(ctx: CliContext, message: str, default: str = "") -> str:
    try:
        answer = ctx.prompter.text(message, default=default, commands=False).strip()
    except KeyboardInterrupt:
        raise Cancelled from None
    return answer or default


def _confirm(ctx: CliContext, message: str, *, default: bool = False) -> bool:
    try:
        return ctx.prompter.confirm(message, default=default)
    except KeyboardInterrupt:
        raise Cancelled from None


def _secret(ctx: CliContext, message: str) -> SecretStr:
    while True:
        try:
            value = ctx.prompter.secret(message)
        except KeyboardInterrupt:
            raise Cancelled from None
        if value:
            return SecretStr(value)
        _say(ctx, "A value is required (Ctrl+C to cancel).", "warn")


def _report(ctx: CliContext, exc: BaseException) -> None:
    friendly = describe_error(exc, debug=ctx.options.debug)
    _say(ctx, f"{ctx.glyphs.failed} {friendly.headline} [{friendly.category}]", "err")
    _say(ctx, scrub(str(exc))[:400])


def _connections(ctx: CliContext) -> list[RepoConnection]:
    if ctx.targets is None:
        return []
    with ctx.session() as db:
        rows = ctx.targets.connections(db).list()
        for row in rows:
            db.expunge(row)
        return rows


# ----- start-up & quick switch ----------------------------------------------------------------


def _try_silent_connection(ctx: CliContext, row: RepoConnection) -> bool:
    """Switch to ``row`` without prompting if its credentials are already stored."""
    assert ctx.targets is not None
    target = target_of(row)
    try:
        with ctx.session() as db:
            ctx.targets.credentials_for(db, target)
    except Exception:  # noqa: BLE001 - fall back to .env target silently
        return False
    ctx.targets.choose(target)
    return True


def _env_has_target(ctx: CliContext) -> bool:
    try:
        return bool(_base_gitlab(ctx).gitlab_target_project.strip())
    except Exception:  # noqa: BLE001
        return False


def choose_target(ctx: CliContext, requested: str | None = None) -> None:
    """Select the session target at start-up without blocking when a default exists.

    * Explicit ``--repo``: selects ``default``/``.env`` or the named saved connection.
    * Normal launch: uses the remembered default connection if stored, else the ``.env`` default
      (or the first saved connection with credentials). Prompts upfront only on a brand-new
      unconfigured setup where neither ``.env`` nor a saved connection has a target project.
    """
    targets = ctx.targets
    if targets is None or ctx.options.local_fixture:
        return
    rows = _connections(ctx)
    if requested:
        wanted = requested.strip().casefold()
        if wanted in {"default", ".env"}:
            targets.use_default()
            return
        match = next(
            (r for r in rows if wanted in (r.label.casefold(), r.project_path.casefold())), None
        )
        if match is None:
            raise RepoConnectionError(f"no saved repository connection named {requested!r}")
        _use_connection(ctx, match)
        return

    remembered = read_config(ctx.config_dir).get(CONFIG_DEFAULT_CONNECTION)
    if remembered and remembered != "default":
        match = next((r for r in rows if str(r.connection_id) == remembered), None)
        if match is not None and _try_silent_connection(ctx, match):
            return

    if _env_has_target(ctx):
        return

    for row in rows:
        if _try_silent_connection(ctx, row):
            return

    if not ctx.prompter.interactive:
        return

    # First-run welcome: neither .env nor a saved connection has a repository ready yet.
    options = [
        Option(
            "new",
            "Connect a GitLab repository",
            "verify tokens and save in your OS credential store",
        ),
        Option(
            "setup",
            "Run Environment Doctor first",
            "check Docker, database, proxies and sandbox images",
        ),
        Option("skip", "Continue to Home without a target", "configure later from Settings"),
    ]
    try:
        choice = ctx.prompter.select("Welcome — no target repository is configured yet", options)
    except KeyboardInterrupt:
        return
    if choice == "new":
        connect_repository(ctx)
    elif choice == "setup":
        from gtaf_factory.cli.screens.ops import setup_screen

        setup_screen(ctx)


def quick_switch_repo(ctx: CliContext) -> None:
    """Fast repository switcher screen (``r`` on Home, or ``/repo``)."""
    targets = ctx.targets
    if targets is None or ctx.options.local_fixture:
        _say(ctx, "Repository switching is unavailable in local-fixture mode.", "warn")
        return
    begin_screen(ctx, "Switch repository")
    current = targets.target
    _say(ctx, f"Active target: {current.describe()}", "key")
    rows = _connections(ctx)
    default_desc = targets.base_gitlab().gitlab_target_project.strip() or "not set in .env"
    options: list[Option] = [
        Option(
            "default",
            f".env default ({default_desc})",
            "active" if current.is_default else "switch to .env target",
            section="TARGETS",
            badge="● active" if current.is_default else "",
            badge_style="fg:ansigreen bold",
        )
    ]
    for r in rows:
        is_current = current.connection_id == r.connection_id
        push_note = "push allowed" if r.allowed else "dry run"
        options.append(
            Option(
                str(r.connection_id),
                f"{r.project_path} @ {r.base_branch}",
                f"{r.label} · {push_note}",
                section="TARGETS",
                badge="● active" if is_current else "",
                badge_style="fg:ansigreen bold",
            )
        )
    options += [
        Option(
            "new",
            "Connect another repository",
            "verify tokens and add to this list",
            section="MANAGE",
        ),
        Option(
            "manage",
            "Manage repositories & credentials",
            "rotate tokens, push permission, startup default",
            section="MANAGE",
        ),
        Option("back", "Back", section="MANAGE"),
    ]
    try:
        choice = ctx.prompter.select("", options, default=len(options) - 1)
    except KeyboardInterrupt:
        return
    if choice == "default":
        chosen = targets.use_default()
        write_config(ctx.config_dir, {CONFIG_DEFAULT_CONNECTION: "default"})
        _say(ctx, f"{ctx.glyphs.ok} Working on {chosen.describe()}.", "ok")
    elif choice == "new":
        connect_repository(ctx)
    elif choice == "manage":
        repositories_menu(ctx)
    else:
        row = next((r for r in rows if str(r.connection_id) == choice), None)
        if row is not None:
            _use_connection(ctx, row)


def _use_connection(ctx: CliContext, row: RepoConnection) -> None:
    assert ctx.targets is not None
    target = target_of(row)
    if _have_credentials(ctx, target):
        ctx.targets.choose(target)
        _say(ctx, f"{ctx.glyphs.ok} Working on {target.describe()}.", "ok")


def _have_credentials(ctx: CliContext, target: RepoTarget) -> bool:
    """True when the target's credentials are at hand; asks for them when they are not."""
    assert ctx.targets is not None and target.connection_id is not None
    try:
        with ctx.session() as db:
            ctx.targets.credentials_for(db, target)
        return True
    except (MissingCredentialsError, SecretStoreError) as exc:
        _say(ctx, str(exc), "warn")
    except RepoConnectionError as exc:
        _say(ctx, str(exc), "err")
        return False
    try:
        return update_credentials(ctx, target) is not None
    except Cancelled:
        _say(ctx, "Cancelled.")
        return False


# ----- the wizard -----------------------------------------------------------------------------


def _split_repo_link(text: str, default_url: str) -> tuple[str, str]:
    """A repository link (or ``group/project``) as (server, project); either may be empty.

    A link like ``https://gitlab.com/group/project/-/tree/main`` gives the project without the
    page part; a bare ``group/project`` is taken to be on ``default_url``.
    """
    text = text.strip()
    parts = urlsplit(text)
    if not parts.scheme or not parts.netloc:
        return (
            (default_url.rstrip("/"), text.strip("/").removesuffix(".git"))
            if "/" in text
            else (text, "")
        )
    path = parts.path.split("/-/")[0].strip("/").removesuffix(".git")
    return f"{parts.scheme}://{parts.netloc}", path


def _same_server(a: str, b: str) -> bool:
    return a.rstrip("/").casefold() == b.rstrip("/").casefold()


def _env_bot_tokens(
    base: GitLabSettings, url: str
) -> tuple[SecretStr, SecretStr, SecretStr] | None:
    """The ``.env`` bot's three tokens, when they may be offered for a repository on ``url``.

    Only for the same GitLab server: a token must never be sent to another host.
    """
    tokens = (base.gitlab_read_token, base.gitlab_write_token, base.gitlab_mr_token)
    if not _same_server(base.gitlab_url, url) or not all(t.get_secret_value() for t in tokens):
        return None
    return tokens


def _ask_credentials(
    ctx: CliContext, base: GitLabSettings | None = None, url: str = ""
) -> RepoCredentials:
    env_tokens = _env_bot_tokens(base, url) if base is not None else None
    if (
        base is not None
        and env_tokens is not None
        and _confirm(
            ctx,
            f"Use the bot account from .env ({base.gitlab_bot_name}) for this repository? Its "
            "tokens are checked against the project and saved to the credential store like any "
            "others; it must already be a Developer there",
            default=True,
        )
    ):
        llm = None
        if not _confirm(
            ctx, "Use the language-model key from .env for this repository?", default=True
        ):
            llm = _secret(ctx, "Language-model API key")
        read, write, mr = env_tokens
        return RepoCredentials(gitlab_read=read, gitlab_write=write, gitlab_mr=mr, llm_api_key=llm)
    _say(
        ctx,
        "Tokens are read hidden and never shown, logged or written to a file. Use a bot "
        "account's tokens with Developer access (not Maintainer or Owner).",
    )
    read = _secret(ctx, "GitLab read token")
    same = _confirm(ctx, "Use the same token for write (push) and merge requests?")
    write = read if same else _secret(ctx, "GitLab write (push) token")
    mr = read if same else _secret(ctx, "GitLab merge-request token")
    llm = None
    if not _confirm(ctx, "Use the language-model key from .env for this repository?", default=True):
        llm = _secret(ctx, "Language-model API key")
    return RepoCredentials(gitlab_read=read, gitlab_write=write, gitlab_mr=mr, llm_api_key=llm)


def _base_gitlab(ctx: CliContext) -> GitLabSettings:
    assert ctx.targets is not None
    try:
        return ctx.targets.base_gitlab()
    except ValidationError:
        return GitLabSettings(_env_file=None)  # type: ignore[call-arg]


def connect_repository(ctx: CliContext) -> RepoTarget | None:
    """Collect, verify and (optionally) save a new connection; make it the session target."""
    targets = ctx.targets
    if targets is None:
        return None
    begin_screen(ctx, "Connect a repository")
    base = _base_gitlab(ctx)
    try:
        _say(ctx, "Enter the GitLab repository you want the factory to work on (the target).")
        link = _ask(ctx, "Target repository link (for example https://gitlab.com/group/project)")
        url, project = _split_repo_link(link, base.gitlab_url)
        if "://" not in url:
            _say(ctx, "That is not a GitLab link. Nothing was saved.", "warn")
            return None
        if not project:
            project = _ask(ctx, "Project path on that site (group/project)")
        branch = _ask(ctx, "Base branch (work starts from it; must be protected)", "main")
        label = _ask(ctx, "Short name for this connection", project.rsplit("/", 1)[-1])
        bot_name = _ask(ctx, "Commit author name", base.gitlab_bot_name)
        bot_email = _ask(ctx, "Commit author email", base.gitlab_bot_email)
        if not project or not label:
            _say(ctx, "A project and a name are required. Nothing was saved.", "warn")
            return None
        new = NewConnection(
            label=label[:LABEL_MAX],
            gitlab_url=url,
            project_path=project,
            base_branch=branch,
            bot_name=bot_name,
            bot_email=bot_email,
        )
        target = RepoTarget(
            label=new.label,
            gitlab_url=url,
            project_path=project,
            base_branch=branch,
            bot_name=bot_name,
            bot_email=bot_email,
        )
        credentials = _ask_credentials(ctx, base, url)
    except Cancelled:
        _say(ctx, "Cancelled. Nothing was saved.")
        return None

    _say(ctx, "Checking the tokens against GitLab (read-only)...")
    try:
        with ctx.session() as db:
            service = targets.connections(db)
            verification = service.verify(target, credentials, base)
            store = service.store
    except Exception as exc:  # noqa: BLE001 - shown to the person; nothing was saved
        _report(ctx, exc)
        if isinstance(exc, RepositoryNotFoundError):
            _say(
                ctx,
                f"GitLab says '{project}' was not found. It answers the same way when the "
                "token's account cannot see the project, so check that (1) the path is spelled "
                "exactly as in the project's GitLab address, and (2) the bot account was added "
                "to that project as a Developer."
                + (
                    " (These were the .env bot's tokens; project access tokens of another "
                    "project cannot open this one, so a personal access token of the bot is "
                    "needed.)"
                    if credentials.gitlab_read is base.gitlab_read_token
                    else ""
                ),
                "warn",
            )
        elif credentials.gitlab_read is base.gitlab_read_token:
            _say(
                ctx,
                "These were the .env bot's tokens. If they are project access tokens of another "
                "project they cannot open this one: connect again and type this project's own "
                "tokens (or use a personal access token of the bot).",
                "warn",
            )
        _say(ctx, "Nothing was saved.")
        return None
    _say(
        ctx,
        f"{ctx.glyphs.ok} {verification.path_with_namespace} (project {verification.project_id}): "
        f"base branch {verification.base_branch} is protected; write access level "
        f"{verification.write_access_level}, merge-request access level "
        f"{verification.mr_access_level}.",
        "ok",
    )
    try:
        allowed = _confirm(
            ctx,
            f"Allow the factory to push ai-factory/... branches to "
            f"{verification.path_with_namespace} and open Draft merge requests there?",
        )
        if store.persistent:
            save = _confirm(ctx, f"Save the tokens in {store.description}?", default=True)
        else:
            save = False
            if not _confirm(
                ctx,
                "No secure credential store is available: the tokens are kept for this session "
                "only. Continue?",
                default=True,
            ):
                raise Cancelled
    except Cancelled:
        _say(ctx, "Cancelled. Nothing was saved.")
        return None
    try:
        with ctx.session() as db:
            row = targets.connections(db).create(
                new,
                credentials,
                verification,
                created_by=ctx.actor.actor_id,
                allowed=allowed,
                save_secrets=save,
            )
            db.commit()
            chosen = target_of(row)
    except Exception as exc:  # noqa: BLE001
        _report(ctx, exc)
        return None
    targets.choose(chosen, credentials)
    _say(ctx, f"{ctx.glyphs.ok} Connected. Working on {chosen.describe()}.", "ok")
    _confirm_listed(ctx, chosen)
    if not save:
        _say(ctx, "The tokens are kept for this session only; you will be asked again later.")
    if not allowed:
        _say(
            ctx,
            "Pushing is not allowed for this repository yet: PM and Design run, delivery stops "
            "until you allow it (Settings → Repositories).",
            "warn",
        )
    return chosen


def _database_name() -> str:
    """Host and database of the configured URL, never the credentials."""
    try:
        url = make_url(app_settings.database_url)
    except ArgumentError:
        return "the configured database"
    return f"{url.host or 'local'}/{url.database or '?'}"


def _confirm_listed(ctx: CliContext, chosen: RepoTarget) -> None:
    """Read the connection back in a fresh session, so a save that did not stick is not silent."""
    try:
        listed = any(r.connection_id == chosen.connection_id for r in _connections(ctx))
    except Exception as exc:  # noqa: BLE001 - only a check; the save itself already succeeded
        _report(ctx, exc)
        return
    if listed:
        _say(
            ctx,
            f"Saved in {_database_name()}: it will be listed at start-up next to the .env "
            "repository.",
        )
    else:
        _say(
            ctx,
            f"The connection was written but is not listed when read back from "
            f"{_database_name()}. It will not appear at the next start-up; please report this.",
            "err",
        )


def update_credentials(ctx: CliContext, target: RepoTarget) -> RepoTarget | None:
    """Type a connection's tokens again; accepted only when they open the same GitLab project.

    Raises ``Cancelled`` when the person backs out while typing.
    """
    targets = ctx.targets
    assert targets is not None and target.connection_id is not None
    _say(ctx, f"Enter the tokens for {target.describe()}.")
    credentials = _ask_credentials(ctx)
    try:
        with ctx.session() as db:
            service = targets.connections(db)
            verification = service.verify(target, credentials, _base_gitlab(ctx))
            save = service.store.persistent and _confirm(
                ctx, f"Save them in {service.store.description}?", default=True
            )
            row = service.update_credentials(
                target.connection_id, credentials, verification, save_secrets=save
            )
            db.commit()
            updated = target_of(row)
    except Cancelled:
        raise
    except Exception as exc:  # noqa: BLE001
        _report(ctx, exc)
        return None
    targets.remember(target.connection_id, credentials)
    _say(ctx, f"{ctx.glyphs.ok} Credentials accepted for {updated.describe()}.", "ok")
    return updated


def ensure_workflow_credentials(ctx: CliContext, workflow_id: uuid.UUID) -> bool:
    """Before running ``workflow_id``: its repository's credentials must be at hand."""
    targets = ctx.targets
    if targets is None:
        return True
    with ctx.session() as db:
        workflow = db.get(Workflow, workflow_id)
        if workflow is None or workflow.repo_connection_id is None:
            return True
        try:
            target = targets.target_of_workflow(db, workflow_id)
        except RepoConnectionError as exc:
            _say(ctx, str(exc), "err")
            return False
    return _have_credentials(ctx, target)


# ----- settings: repositories -----------------------------------------------------------------


def _connection_table(ctx: CliContext, rows: list[RepoConnection]) -> Table:
    assert ctx.targets is not None
    table = Table(box=None, padding=(0, 2))
    for column in ("Name", "Project", "Base", "Push", "Tokens", "Checked"):
        table.add_column(column)
    with ctx.session() as db:
        store = ctx.targets.connections(db).store
    for row in rows:
        try:
            saved = store.get(row.connection_id, SecretKind.GITLAB_READ) is not None
        except SecretStoreError:
            saved = False
        table.add_row(
            row.label,
            row.project_path,
            row.base_branch,
            "allowed" if row.allowed else "not allowed",
            "saved" if saved else "not saved",
            row.last_verified_at.strftime("%Y-%m-%d") if row.last_verified_at else "never",
        )
    return table


def repositories_menu(ctx: CliContext) -> None:
    targets = ctx.targets
    if targets is None:
        return
    while True:
        begin_screen(ctx, "Settings / info", "Repositories")
        _say(ctx, f"This session works on: {targets.target.describe()}", "key")
        rows = _connections(ctx)
        if rows:
            ctx.console.print(_connection_table(ctx, rows))
        else:
            _say(ctx, "No saved connections: only the .env repository is configured.")
        options = [Option("connect", "Connect another repository")]
        if not targets.target.is_default:
            options.append(Option("default", "Switch this session to the .env repository"))
        options += [Option(f"open:{r.connection_id}", f"Manage {r.label}") for r in rows]
        options.append(Option("back", "Back"))
        try:
            choice = ctx.prompter.select("", options, default=len(options) - 1)
        except KeyboardInterrupt:
            return
        if choice == "connect":
            connect_repository(ctx)
        elif choice == "default":
            _say(ctx, f"{ctx.glyphs.ok} Working on {targets.use_default().describe()}.", "ok")
        elif choice.startswith("open:"):
            row = next(r for r in rows if f"open:{r.connection_id}" == choice)
            _manage(ctx, row)
        else:
            return


def _manage(ctx: CliContext, row: RepoConnection) -> None:
    targets = ctx.targets
    assert targets is not None
    target = target_of(row)
    options = [
        Option("use", "Use it for this session"),
        Option("check", "Check its tokens against GitLab again"),
        Option("tokens", "Enter new tokens (rotate)"),
        Option("allow", "Disallow pushing" if row.allowed else "Allow pushing and Draft MRs"),
        Option("machine", "Offer it first when the factory starts on this machine"),
        Option("remove", "Remove it (deletes its saved tokens)"),
        Option("back", "Back"),
    ]
    try:
        choice = ctx.prompter.select(f"{row.label} ({row.project_path})", options, default=6)
        if choice == "use":
            _use_connection(ctx, row)
        elif choice == "check":
            with ctx.session() as db:
                service = targets.connections(db)
                credentials = targets.credentials_for(db, target)
                assert credentials is not None
                verification = service.verify(target, credentials, _base_gitlab(ctx))
                service.record_verification(row.connection_id, verification)
                db.commit()
            _say(ctx, f"{ctx.glyphs.ok} The tokens still work.", "ok")
        elif choice == "tokens":
            update_credentials(ctx, target)
        elif choice == "allow":
            allow = not row.allowed
            if allow and not _confirm(
                ctx,
                f"Allow pushing ai-factory/... branches to {row.project_path} and opening Draft "
                "merge requests there?",
            ):
                return
            with ctx.session() as db:
                targets.connections(db).set_allowed(row.connection_id, allow, by=ctx.actor.actor_id)
                db.commit()
            if targets.target.connection_id == row.connection_id:
                with ctx.session() as db:
                    targets.choose(target_of(targets.connections(db).get(row.connection_id)))
        elif choice == "machine":
            write_config(ctx.config_dir, {CONFIG_DEFAULT_CONNECTION: str(row.connection_id)})
            _say(ctx, f"{ctx.glyphs.ok} New sessions will offer {row.label} first.", "ok")
        elif choice == "remove":
            with ctx.session() as db:
                active = targets.connections(db).workflows_using(row.connection_id)
            warning = (
                f" {active} unfinished workflow(s) use it and will not be able to continue."
                if active
                else ""
            )
            if not _confirm(ctx, f"Remove {row.label} and delete its saved tokens?{warning}"):
                return
            with ctx.session() as db:
                targets.connections(db).archive(row.connection_id)
                db.commit()
            targets.forget(row.connection_id)
            if targets.target.connection_id == row.connection_id:
                targets.use_default()
            _say(ctx, f"{ctx.glyphs.ok} Removed.", "ok")
    except (KeyboardInterrupt, Cancelled):
        _say(ctx, "Cancelled.")
    except Exception as exc:  # noqa: BLE001 - a failed action returns to the menu
        _report(ctx, exc)


# ----- settings: .env defaults ----------------------------------------------------------------


def env_defaults_menu(ctx: CliContext, path: Path | None = None) -> None:
    """Change the ``.env`` defaults (only the keys in ``gtaf_factory.cli.env_file.EDITABLE``)."""
    path = path or env_path()
    names = {k.name for k in EDITABLE}
    while True:
        begin_screen(ctx, "Settings / info", ".env defaults")
        table = Table(box=None, padding=(0, 2))
        table.add_column("Setting")
        table.add_column("Value", overflow="fold")
        table.add_column("")
        for key, shown in describe(path):
            table.add_row(key.name, shown, key.description)
        ctx.console.print(table)
        options = [Option(k.name, f"Change {k.name}") for k in EDITABLE]
        options.append(Option("back", "Back"))
        try:
            choice = ctx.prompter.select("", options, default=len(options) - 1)
        except KeyboardInterrupt:
            return
        if choice not in names:
            return
        key = editable(choice)
        try:
            if key.secret:
                raw = _secret(ctx, f"New {key.name} (hidden)").get_secret_value()
                shown = "a new value (hidden)"
            else:
                raw = _ask(ctx, f"New {key.name}")
                shown = repr(raw)
            if not _confirm(ctx, f"Write {key.name} = {shown} to {path.name}?"):
                continue
            changed = apply(path, {key.name: raw})
        except Cancelled:
            continue
        except EnvFileError as exc:
            _say(ctx, f"{ctx.glyphs.failed} Not written: {exc}", "err")
            continue
        if not changed:
            _say(ctx, "Unchanged.")
            continue
        _after_env_change(ctx, changed)


def _after_env_change(ctx: CliContext, changed: list[str]) -> None:
    """Make this session use the new ``.env`` values; other processes need a restart.

    The process-wide ``Settings`` object is updated in place (every service holds a reference to
    it); the GitLab and engineering settings are read from ``.env`` again whenever they are built.
    """
    fresh = Settings()
    for name in type(fresh).model_fields:
        setattr(ctx.settings, name, getattr(fresh, name))
    if ctx.targets is not None:
        ctx.targets.reload_defaults()
    shadowed = [name for name in changed if os.environ.get(name)]
    _say(
        ctx,
        f"{ctx.glyphs.ok} Saved {', '.join(changed)}. This session uses the new values now; "
        "restart the API server (if one runs) for it to see them.",
        "ok",
    )
    if shadowed:
        _say(
            ctx,
            f"Note: {', '.join(shadowed)} is also set as an environment variable, which takes "
            "precedence over .env. Unset it for the new value to apply.",
            "warn",
        )


__all__ = [
    "CONFIG_DEFAULT_CONNECTION",
    "choose_target",
    "connect_repository",
    "ensure_workflow_credentials",
    "env_defaults_menu",
    "env_path",
    "quick_switch_repo",
    "repositories_menu",
    "update_credentials",
]
