"""Command validation for commands the *factory itself* launches.

This governs only argv lists the factory passes to the sandbox runner. It does
not see commands a coding agent runs inside its own container; there the
container hardening, network mode, absent credentials and post-run integrity
checks are the real controls. It is not a sandbox-escape defence.
"""

from __future__ import annotations

import shlex
from collections.abc import Sequence
from dataclasses import dataclass

from gtaf_factory.policy_engine import rules
from gtaf_factory.policy_engine.models import CommandsPolicy

SHELL_METACHARACTERS = frozenset(";&|<>`$(){}\n\r")
_STRIPPED_EXTENSIONS = (".exe", ".cmd", ".bat", ".com")


@dataclass(frozen=True)
class CommandVerdict:
    allowed: bool
    rule_id: str | None = None
    message: str = "allowed"


def _deny(rule_id: str, message: str) -> CommandVerdict:
    return CommandVerdict(allowed=False, rule_id=rule_id, message=message)


def normalise_executable(name: str) -> str:
    lowered = name.lower()
    for ext in _STRIPPED_EXTENSIONS:
        if lowered.endswith(ext):
            return lowered[: -len(ext)]
    return lowered


def evaluate_command(argv: object, context: str, policy: CommandsPolicy) -> CommandVerdict:
    # 1. shape
    if not isinstance(argv, (list, tuple)) or not argv:
        return _deny(rules.COMMAND_SHAPE, "command must be a non-empty list of strings")
    if not all(isinstance(a, str) for a in argv):
        return _deny(rules.COMMAND_SHAPE, "every argument must be a string")
    args: Sequence[str] = argv
    if len(args) > policy.max_args:
        return _deny(rules.COMMAND_SHAPE, f"more than {policy.max_args} arguments")
    for arg in args:
        if len(arg) > policy.max_arg_length:
            return _deny(rules.COMMAND_SHAPE, f"an argument exceeds {policy.max_arg_length} chars")
        if "\x00" in arg or "\n" in arg or "\r" in arg:
            return _deny(rules.COMMAND_SHAPE, "arguments may not contain NUL or newlines")
    ctx = policy.contexts.get(context)
    if ctx is None:
        return _deny(rules.COMMAND_SHAPE, f"unknown command context {context!r}")

    # 2. bare executable
    raw = args[0]
    if not raw or "/" in raw or "\\" in raw or raw != raw.strip():
        return _deny(rules.COMMAND_SHAPE, "the executable must be a bare name (no path)")
    exe = normalise_executable(raw)

    # 3. denied everywhere
    if exe in policy.denied_executables:
        return _deny(rules.COMMAND_DENIED_EXECUTABLE, f"executable {exe!r} is denied")

    # 4. context allowlist
    if exe not in ctx.allowed_executables:
        return _deny(rules.COMMAND_NOT_ALLOWED, f"executable {exe!r} is not allowed in {context}")

    # 5. git subcommands
    if exe == "git":
        rest = list(args[1:])
        if not rest or rest[0].startswith("-"):
            return _deny(
                rules.COMMAND_GIT_SUBCOMMAND,
                "git options before the subcommand are not allowed",
            )
        if rest[0] not in ctx.allowed_git_subcommands:
            return _deny(
                rules.COMMAND_GIT_SUBCOMMAND, f"git {rest[0]!r} is not allowed in {context}"
            )

    # 6. denied patterns over the joined command
    joined = " ".join(args)
    for pattern in policy.compiled_denied_patterns:
        if pattern.search(joined):
            return _deny(
                rules.COMMAND_DENIED_PATTERN, f"command matches denied pattern {pattern.pattern!r}"
            )
    return CommandVerdict(allowed=True)


class CommandStringError(ValueError):
    """A repository-configured command string could not be parsed safely."""


def parse_command_string(raw: str) -> list[str]:
    """Split a configured command such as ``npm run lint`` into argv, rejecting shell syntax.

    Commands are always executed as argv lists, never through a shell, so any
    shell metacharacter is refused rather than interpreted.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise CommandStringError("command string is empty")
    bad = sorted({ch for ch in raw if ch in SHELL_METACHARACTERS})
    if bad:
        raise CommandStringError(f"shell metacharacters are not allowed: {''.join(bad)!r}")
    try:
        argv = shlex.split(raw, posix=True)
    except ValueError as exc:
        raise CommandStringError(f"cannot parse command: {exc}") from None
    if not argv:
        raise CommandStringError("command string is empty")
    return argv
