"""Mechanical repair of a generated CI check list that failed its first run in the sandbox.

A check list is run once on a fresh checkout before any agent relies on it
(``gtaf_factory.orchestrator.stacks.verify.verify_check_list``). When a check cannot run for a reason that is the
environment's and not the repository's, two causes have a fix that needs no judgement and widens
nothing:

* **a time-out**: the check gets twice the time, up to the sandbox ceiling (1800 s);
* **a check with no network that needs something nobody downloaded** (``gradle --offline test``
  cannot find a plugin, ``flutter test --no-pub`` a package): the same command is run once more as
  an install step, through the install proxy, before the checks, so that whatever it fetches is
  there when the check runs without a network. That step is not required: a failure of it is the
  repository's own and the check after it gives the verdict.

Everything else (a missing tool, a read-only path, a refused download, a host that is not on the
registry list) is the image's or a person's to change: it is reported with the output and the usual
cause (``gtaf_factory.stacks.diagnose``), never guessed at. The repair changes only ``timeout_seconds`` and adds
install steps that repeat a command already on the list, so the revised list runs nothing the
approved one did not.

Pure: text in, text out; nothing is executed.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import yaml

from gtaf_factory.validation_engine import parse_validation_config

MAX_TIMEOUT_SECONDS = 1800
DEFAULT_TIMEOUT_SECONDS = 300
MAX_ROUNDS = 2
FETCH_SUFFIX = "-fetch"
_NAME_LIMIT = 32
_OFFLINE_FLAGS = re.compile(r"\s--(?:offline|no-pub)\b")
_HEADER = re.compile(r"\A(?:#[^\n]*\n)+")


@dataclass(frozen=True)
class Repair:
    text: str
    changes: tuple[str, ...]


def _fetch_name(name: str, taken: set[str]) -> str:
    base = name[: _NAME_LIMIT - len(FETCH_SUFFIX)] + FETCH_SUFFIX
    candidate, number = base, 2
    while candidate in taken:
        suffix = f"{FETCH_SUFFIX}{number}"
        candidate = name[: _NAME_LIMIT - len(suffix)] + suffix
        number += 1
    return candidate


def _online(command: str) -> str:
    """``command`` as an install step runs it: with the network, so without ``--offline``."""
    return _OFFLINE_FLAGS.sub("", f" {command}").strip()


def repair_check_list(text: str, verification: Mapping[str, Any] | None) -> Repair | None:
    """The check list with the fixes above applied for what ``verification`` says failed, or
    ``None`` when there is nothing this can fix (or it was already tried)."""
    if not verification or verification.get("ok"):
        return None
    document = yaml.safe_load(_HEADER.sub("", text, count=1)) or {}
    checks: list[dict[str, Any]] = copy.deepcopy(list(document.get("checks") or []))
    by_name = {c.get("name"): c for c in checks}
    taken = {str(c.get("name")) for c in checks}
    commands_online = {str(c.get("command")) for c in checks if c.get("network") == "proxy"}
    changes: list[str] = []
    fetches: list[dict[str, Any]] = []
    for failed in verification.get("checks") or []:
        if not isinstance(failed, Mapping):
            continue
        check = by_name.get(failed.get("name"))
        outcome = failed.get("outcome")
        if check is None:
            continue
        if outcome == "TIMEOUT":
            current = int(check.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)
            if current < MAX_TIMEOUT_SECONDS:
                check["timeout_seconds"] = min(current * 2, MAX_TIMEOUT_SECONDS)
                changes.append(
                    f"{check['name']}: time limit {current}s -> {check['timeout_seconds']}s"
                )
        elif outcome == "NETWORK_REFUSED" and check.get("network", "none") == "none":
            command = _online(str(check.get("command")))
            if command in commands_online:
                continue  # already fetched once; a second round would change nothing
            fetch: dict[str, Any] = {
                "name": _fetch_name(str(check["name"]), taken),
                "command": command,
                "kind": "install",
                "network": "proxy",
                "required": False,
            }
            for key in ("working_directory", "env", "timeout_seconds", "memory", "cpus", "pids"):
                if key in check:
                    fetch[key] = check[key]
            taken.add(fetch["name"])
            commands_online.add(command)
            fetches.append(fetch)
            changes.append(
                f"{check['name']}: ran `{command}` once with the network first, so that what it "
                "needs is already downloaded when it runs without one"
            )
    if not changes:
        return None
    first_check = next(
        (
            i
            for i, c in enumerate(checks)
            if c.get("kind") != "install" and c.get("network") != "proxy"
        ),
        len(checks),
    )
    revised = [*checks[:first_check], *fetches, *checks[first_check:]]
    document["checks"] = revised
    header = _HEADER.match(text)
    new_text = (header.group(0) if header else "") + yaml.safe_dump(document, sort_keys=False)
    parse_validation_config(new_text, source="repaired check list")  # never hand back a bad one
    return Repair(new_text, tuple(changes))


__all__ = ["MAX_ROUNDS", "Repair", "repair_check_list"]
