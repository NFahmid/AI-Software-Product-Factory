"""CLI-only settings: where the user's config lives and the few environment switches.

Everything about the factory itself (database, models, GitLab) is read from the existing
settings classes; this module adds only what is about the person at the terminal.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from datetime import tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

APP_DIR_NAME = "ai-factory"
CONFIG_FILE = "config.json"

ENV_ACTOR = "FACTORY_ACTOR_ID"
ENV_TIMEZONE = "FACTORY_TIMEZONE"
ENV_CONFIG_DIR = "FACTORY_CONFIG_DIR"

#: The config-file key of the design gate: "on" asks for a person's approval of the Design Agent's
#: output before implementation starts. Off (or absent) is the original behaviour.
CONFIG_DESIGN_APPROVAL = "design_approval"


class InvalidTimezoneError(ValueError):
    """``FACTORY_TIMEZONE`` names a zone this machine does not know."""


def config_dir(environ: dict[str, str] | None = None) -> Path:
    """The user's config directory: ``FACTORY_CONFIG_DIR``, else the platform's convention."""
    env = os.environ if environ is None else environ
    if env.get(ENV_CONFIG_DIR):
        return Path(env[ENV_CONFIG_DIR])
    if sys.platform == "win32":
        base = env.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    else:
        base = env.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / APP_DIR_NAME


def read_config(directory: Path) -> dict[str, str]:
    """The saved config, or ``{}`` when there is none or it cannot be read (never an error)."""
    try:
        data = json.loads((directory / CONFIG_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}


def write_config(directory: Path, values: dict[str, str]) -> None:
    """Merge ``values`` into the saved config. Only plain strings are stored: never a secret."""
    directory.mkdir(parents=True, exist_ok=True)
    merged = {**read_config(directory), **values}
    (directory / CONFIG_FILE).write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")


def design_approval_enabled(directory: Path) -> bool:
    """Whether the saved config asks for the design gate (anything but "on" is off)."""
    return read_config(directory).get(CONFIG_DESIGN_APPROVAL) == "on"


def resolve_timezone(name: str | None) -> tzinfo | None:
    """The zone months are cut in: ``None`` is the system's local time."""
    if not name or not name.strip():
        return None
    try:
        return ZoneInfo(name.strip())
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise InvalidTimezoneError(f"unknown time zone {name!r} (set {ENV_TIMEZONE})") from exc


@dataclass(frozen=True)
class CliOptions:
    """What the command line chose for this run."""

    actor: str | None = None
    plain: bool = False
    debug: bool = False
    #: Pushing to the real GitLab remote needs this flag, like ``engineer_cli --allow-push``.
    allow_push: bool = False
    #: Work against a local bare repository instead of GitLab (one engineering iteration only).
    local_fixture: bool = False
    #: ``--repo``: the saved connection (name or project) or ``default`` to work on; None: ask.
    repo: str | None = None
    #: ``factory run --discard-version``: discard the workflow's local version when it ends.
    discard_version: bool = False
    #: ``factory run --delete-local-copy``: delete the workflow's local copy when it ends.
    delete_local_copy: bool = False
    #: ``--run-app``: start the project's app (LOCAL_PREVIEW_APP_ENABLED) in a session that is not
    #: interactive too; interactive sessions start it without the flag.
    run_app: bool = False

    @property
    def push_mode(self) -> str:
        if self.local_fixture:
            return "local fixture"
        return "live push" if self.allow_push else "dry run"
