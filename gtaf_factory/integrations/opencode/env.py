"""The environment OpenCode is started with: an explicit allowlist, nothing inherited.

Kept in one small module so that moving execution into Docker only has to replace this
(the container gets its own env and secret list from the sandbox policy).
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterable, Mapping

# Needed for OpenCode (and the git it spawns) to find binaries, config and credentials.
_COMMON = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TZ")
_POSIX = (
    "USER",
    "LOGNAME",
    "SHELL",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_STATE_HOME",
)
_WINDOWS = (
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "USERNAME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "TEMP",
    "TMP",
)

BASE_ENV_NAMES: tuple[str, ...] = _COMMON + (_WINDOWS if sys.platform == "win32" else _POSIX)
# The one provider key forwarded by default (OpenCode can also read its own auth store).
DEFAULT_API_KEY_VARS: tuple[str, ...] = ("OPENROUTER_API_KEY",)


#: OpenCode's permission rules, passed in the variable it reads its configuration from.
#:
#: A headless run cannot ask anyone, so a request OpenCode would ask about is auto-rejected, and a
#: rejection ends the whole session (exit 0, nothing written). That is how a run died after the
#: agent tried to create a scratch file in ``/tmp``. A rule that *denies* the same request is
#: answered to the agent as an error it can read ("a rule prevents this tool call"), and the
#: session goes on. Verified against OpenCode 1.19.0 (``tests/integrations/opencode``).
#:
#: * ``external_directory``: anything outside the working directory (the sandbox mounts only the
#:   workspace; ``/tmp`` is a throw-away tmpfs the agent has no use for).
#: * ``doom_loop``: the same tool call repeated over and over.
OPENCODE_PERMISSIONS: dict[str, str] = {"external_directory": "deny", "doom_loop": "deny"}
OPENCODE_CONFIG_VAR = "OPENCODE_CONFIG_CONTENT"


def opencode_config_env(provider: str | None = None, model: str | None = None) -> dict[str, str]:
    """``{OPENCODE_CONFIG_CONTENT: <json>}``: the permission rules above, nothing secret.

    With ``provider`` and ``model`` the model is also declared under that provider. OpenCode
    only accepts models in its bundled catalogue, and the sandbox has no internet to refresh
    it, so a model the provider released after the image was built ("Model not found") would
    otherwise be refused. Declaring it merges with the catalogue entry when there is one.
    """
    config: dict[str, object] = {"permission": dict(OPENCODE_PERMISSIONS)}
    if provider and model:
        config["provider"] = {provider: {"models": {model: {}}}}
    return {OPENCODE_CONFIG_VAR: json.dumps(config, separators=(",", ":"))}


def build_env(
    source: Mapping[str, str] | None = None,
    api_key_vars: Iterable[str] = DEFAULT_API_KEY_VARS,
) -> dict[str, str]:
    """Copy only the allowlisted variables (and set provider keys) from ``source``."""
    source = os.environ if source is None else source
    wanted = {name.upper() for name in (*BASE_ENV_NAMES, *api_key_vars)}
    return {name: value for name, value in source.items() if name.upper() in wanted and value}


def secret_values(env: Mapping[str, str], api_key_vars: Iterable[str]) -> list[str]:
    """The secret values present in ``env``, for exact-value redaction."""
    names = {name.upper() for name in api_key_vars}
    return [value for name, value in env.items() if name.upper() in names]
