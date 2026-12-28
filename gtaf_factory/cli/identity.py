"""Who is at the keyboard: the actor id recorded on every human decision.

Resolution order: ``--actor``, then ``FACTORY_ACTOR_ID``, then the saved config file, then a prompt
on first run (suggesting ``git config user.email``) whose answer is saved. The id is validated
exactly as the API validates the ``X-Actor-Id`` header: not blank (``get_human_actor_id``) and not
one of the system's own identities (``get_human_decider``), both through
``gtaf_factory.orchestrator.workflows.decisions``. It is recorded as the approver exactly as the API records it.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from gtaf_factory.cli.settings import ENV_ACTOR, read_config, write_config
from gtaf_factory.orchestrator.workflows.decisions import (
    non_human_actor_problem,
    normalize_actor_id,
)

SOURCE_FLAG = "--actor"
SOURCE_ENV = ENV_ACTOR
SOURCE_CONFIG = "saved config"
SOURCE_PROMPT = "prompt"
MAX_PROMPTS = 3


class ActorError(Exception):
    """No usable human identity could be resolved."""


@dataclass(frozen=True)
class ActorResolution:
    actor_id: str
    source: str


def check_actor(raw: str | None) -> str:
    """The normalized id, or ``ActorError`` saying why it cannot decide a gate."""
    actor = normalize_actor_id(raw)
    if actor is None:
        raise ActorError("The actor id must not be blank.")
    problem = non_human_actor_problem(actor)
    if problem is not None:
        raise ActorError(f"{actor!r}: {problem}")
    return actor


def git_user_email(timeout: float = 2.0) -> str | None:
    """``git config user.email`` of the current directory, or None if git cannot say."""
    try:
        done = subprocess.run(  # noqa: S603, S607 - fixed argument list, no shell
            ["git", "config", "user.email"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    email = done.stdout.strip()
    return email or None


def resolve_actor(
    flag: str | None,
    *,
    environ: dict[str, str] | None = None,
    config_directory: Path,
    ask: Callable[[str, str | None], str] | None = None,
    suggest: Callable[[], str | None] = git_user_email,
) -> ActorResolution:
    """Resolve the actor id; ``ask(message, suggestion)`` is the first-run prompt (None: no TTY)."""
    env = os.environ if environ is None else environ
    if flag is not None:
        return ActorResolution(check_actor(flag), SOURCE_FLAG)
    if env.get(ENV_ACTOR, "").strip():
        return ActorResolution(check_actor(env[ENV_ACTOR]), SOURCE_ENV)

    saved = read_config(config_directory).get("actor_id")
    if saved is not None:
        try:
            return ActorResolution(check_actor(saved), SOURCE_CONFIG)
        except ActorError:
            pass  # a bad saved value is asked for again, not trusted

    if ask is None:
        raise ActorError(
            f"Who are you? Give an identity with --actor or {ENV_ACTOR}; it is recorded on every "
            "approval you make."
        )
    suggestion = suggest()
    last: ActorError | None = None
    for _ in range(MAX_PROMPTS):
        answer = ask("Your name or e-mail, recorded on every decision you make", suggestion)
        try:
            actor = check_actor(answer)
        except ActorError as exc:
            last = exc
            continue
        write_config(config_directory, {"actor_id": actor})
        return ActorResolution(actor, SOURCE_PROMPT)
    raise ActorError(str(last) if last else "No identity was given.")
