"""Hard path boundary for factory self-modification runs.

Enforces an explicit allowlist and blocklist on relative paths inside the factory's own repository
before any self-improvement commit or branch push can proceed.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Iterable

_ALLOWED_PATTERNS = tuple(
    re.compile(p)
    for p in (
        r"^gtaf_factory/prompts/[a-z0-9_]+/(__init__|v\d+)\.py$",
        r"^gtaf_factory/orchestrator/validation/[a-z0-9_]+\.py$",
        r"^gtaf_factory/agents/[a-z0-9_]+(/[a-z0-9_]+)*\.py$",
        r"^gtaf_factory/orchestrator/(pm|design|investigation|review|repo_profile)(/[a-z0-9_]+)+\.py$",
        r"^tests(/[a-z0-9_]+)+/test_[a-z0-9_]+\.py$",
    )
)

_BLOCKED_PREFIXES = (
    "gtaf_factory/policy_engine/",
    "gtaf_factory/policies/",
    "gtaf_factory/sandbox/",
    "gtaf_factory/integrations/",
    "gtaf_factory/database/",
    "gtaf_factory/engineering/",
    "gtaf_factory/orchestrator/self_improve/",
    "gtaf_factory/orchestrator/audit/",
    "gtaf_factory/scripts/",
    "validation_configs/",
    "devtools/",
    "docs/",
    ".git/",
    ".github/",
    ".gitlab/",
    ".gitlab-ci.yml",
    "Dockerfile",
    "docker-compose",
    "pyproject.toml",
    "alembic.ini",
    "CLAUDE.md",
    "README.md",
    # Tests that guard the security boundary itself must not be rewritten by a self-improve patch.
    "tests/security/",
    "tests/policy/",
    "tests/sandbox/",
    "tests/orchestrator/self_improve/",
)

# Security-sensitive files that sit inside otherwise-allowlisted directories.
_BLOCKED_FILES = frozenset(
    {
        # Chooses host vs docker executor and the sandbox secret.
        "gtaf_factory/agents/engineer/factory.py",
        # Decides which repository files are read into agent prompts.
        "gtaf_factory/agents/repo_profile/code_map.py",
        # Fences untrusted repository text inside prompts.
        "gtaf_factory/agents/common/fence.py",
        "gtaf_factory/agents/engineer/context/render.py",
        # Secret scanning (also covered by the engineering/ prefix; listed so it stays blocked).
        "gtaf_factory/engineering/secret_scan.py",
    }
)


class ProtectedFactoryPathError(ValueError):
    """A self-improvement patch attempted to touch a forbidden or non-allowlisted factory path."""


def normalize_factory_path(raw: str) -> str:
    if "\\" in raw or "\x00" in raw or raw.startswith("/") or ":" in raw.split("/", 1)[0]:
        raise ProtectedFactoryPathError(f"{raw!r} is not a valid repository-relative POSIX path")
    norm = posixpath.normpath(raw)
    if norm.startswith("..") or norm == ".":
        raise ProtectedFactoryPathError(f"{raw!r} escapes the factory repository")
    return norm


def assert_allowed_factory_paths(paths: Iterable[str]) -> list[str]:
    """Validate and return normalized paths; raise ``ProtectedFactoryPathError`` on any violation."""
    checked: list[str] = []
    for raw in paths:
        path = normalize_factory_path(raw)
        if path.startswith(".env"):
            raise ProtectedFactoryPathError(f"{path} is a secret/environment file and is blocked")
        if path in _BLOCKED_FILES:
            raise ProtectedFactoryPathError(
                f"{path} is a security-sensitive factory file and cannot be modified"
            )
        for blocked in _BLOCKED_PREFIXES:
            if path == blocked.rstrip("/") or path.startswith(blocked):
                raise ProtectedFactoryPathError(
                    f"{path} is inside a protected factory subsystem ({blocked}) and cannot be modified"
                )
        if not any(rule.fullmatch(path) for rule in _ALLOWED_PATTERNS):
            raise ProtectedFactoryPathError(
                f"{path} is outside the self-improver's writable allowlist"
            )
        checked.append(path)
    if not checked:
        raise ProtectedFactoryPathError("Self-improvement patch produced no allowed file changes")
    return checked
