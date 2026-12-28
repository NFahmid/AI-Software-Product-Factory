"""Strict, fail-closed policy loading.

Any problem (missing/unreadable file, invalid YAML, duplicate keys, anchors,
aliases, tags, unknown keys, wrong types, out-of-bounds values, invariant
violations, a policy directory inside the workspace root or writable by
others) raises ``PolicyLoadError``. There is no fallback policy.
"""

from __future__ import annotations

import hashlib
import json
import stat
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, TypeVar

import yaml
from pydantic import BaseModel, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict
from yaml.constructor import ConstructorError
from yaml.events import AliasEvent, CollectionStartEvent, ScalarEvent
from yaml.nodes import MappingNode, Node

from gtaf_factory.factory_common.paths import DEFAULT_WORKSPACE_ROOT
from gtaf_factory.policy_engine.errors import PolicyLoadError
from gtaf_factory.policy_engine.invariants import FORBIDDEN_YAML_KEYS
from gtaf_factory.policy_engine.models import ApprovalPolicy, RetryPolicy, SecurityPolicy
from gtaf_factory.policy_engine.rules import POLICY_INVARIANT
from gtaf_factory.stacks import StackRegistryError, get_registry

SECURITY_FILE = "security_policy.yaml"
RETRY_FILE = "retry_policy.yaml"
APPROVAL_FILE = "approval_policy.yaml"
POLICY_FILES: tuple[str, ...] = (SECURITY_FILE, RETRY_FILE, APPROVAL_FILE)
MAX_POLICY_FILE_BYTES = 256 * 1024
POLICY_INVALID = "policy.invalid"

M = TypeVar("M", bound=BaseModel)


class _LocationSettings(BaseSettings):
    """Where the policy lives and the workspace root it must stay out of."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", env_ignore_empty=True
    )
    factory_policy_dir: str | None = None
    factory_workspace_root: str = DEFAULT_WORKSPACE_ROOT


# ----- strict YAML ------------------------------------------------------------------------


class StrictSafeLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate keys, non-string keys, anchors, aliases and tags."""

    def compose_node(self, parent: Node | None, index: Any) -> Node | None:  # type: ignore[override]
        event = self.peek_event()
        if isinstance(event, AliasEvent):
            raise ConstructorError(None, None, "YAML aliases are not allowed", event.start_mark)
        anchor = getattr(event, "anchor", None)
        if anchor is not None:
            raise ConstructorError(None, None, "YAML anchors are not allowed", event.start_mark)
        tag = getattr(event, "tag", None)
        if tag is not None:
            explicit = (isinstance(event, ScalarEvent) and not any(event.implicit)) or (
                isinstance(event, CollectionStartEvent) and not event.implicit
            )
            if explicit:
                raise ConstructorError(
                    None, None, f"explicit YAML tags are not allowed ({tag})", event.start_mark
                )
        return super().compose_node(parent, index)  # type: ignore[no-any-return]

    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[Any, Any]:  # type: ignore[override]
        seen: set[Any] = set()
        for key_node, _value_node in node.value:
            key = self.construct_object(key_node, deep=deep)  # type: ignore[no-untyped-call]
            if not isinstance(key, str):
                raise ConstructorError(
                    None, None, f"mapping keys must be strings, got {key!r}", key_node.start_mark
                )
            if key in seen:
                raise ConstructorError(None, None, f"duplicate key {key!r}", key_node.start_mark)
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def parse_yaml(text: str, *, file: str) -> dict[str, Any]:
    try:
        data = yaml.load(text, Loader=StrictSafeLoader)  # noqa: S506 - strict SafeLoader subclass
    except yaml.YAMLError as exc:
        raise PolicyLoadError(f"invalid YAML: {exc}", rule_id=POLICY_INVALID, file=file) from None
    if data is None:
        raise PolicyLoadError("file is empty", rule_id=POLICY_INVALID, file=file)
    if not isinstance(data, dict):
        raise PolicyLoadError("top level must be a mapping", rule_id=POLICY_INVALID, file=file)
    return data


def _walk_keys(tree: Any, path: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(tree, dict):
        for key, value in tree.items():
            here = f"{path}.{key}" if path else str(key)
            yield str(key), here
            yield from _walk_keys(value, here)
    elif isinstance(tree, list):
        for i, item in enumerate(tree):
            yield from _walk_keys(item, f"{path}[{i}]")


def assert_no_forbidden_keys(tree: dict[str, Any], *, file: str) -> None:
    for key, where in _walk_keys(tree):
        if key.lower() in FORBIDDEN_YAML_KEYS:
            raise PolicyLoadError(
                f"key {where!r}: restriction is not configurable",
                rule_id=POLICY_INVARIANT,
                file=file,
                details={"key": key},
            )


def validate_model(model: type[M], data: dict[str, Any], *, file: str) -> M:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        problems = []
        invariant = False
        for err in exc.errors():
            loc = ".".join(str(p) for p in err["loc"]) or "<root>"
            msg = str(err["msg"])
            if "INVARIANT:" in msg:
                invariant = True
                msg = msg.split("INVARIANT:", 1)[1].strip() + " (restriction is not configurable)"
            problems.append(f"{loc}: {msg}")
        raise PolicyLoadError(
            "; ".join(problems[:10]),
            rule_id=POLICY_INVARIANT if invariant else POLICY_INVALID,
            file=file,
            details={"errors": problems[:25]},
        ) from None


# ----- fingerprint ------------------------------------------------------------------------


@dataclass(frozen=True)
class PolicyFingerprint:
    sha256: str
    files: MappingProxyType[str, str]
    loaded_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "sha256": self.sha256,
            "files": dict(self.files),
            "loaded_at": self.loaded_at.isoformat(),
        }


def canonical_hash(models: dict[str, BaseModel]) -> str:
    payload = {name: model.model_dump(mode="json") for name, model in sorted(models.items())}
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class LoadedPolicy:
    directory: Path
    security: SecurityPolicy
    retry: RetryPolicy
    approval: ApprovalPolicy
    fingerprint: PolicyFingerprint


# ----- directory checks -------------------------------------------------------------------


def default_policy_dir() -> Path:
    configured = _LocationSettings().factory_policy_dir
    if configured:
        return Path(configured)
    cwd = Path.cwd() / "policies"
    if cwd.is_dir():
        return cwd
    return Path(__file__).resolve().parent.parent / "policies"


def default_workspace_root() -> Path:
    return Path(_LocationSettings().factory_workspace_root)


def _group_or_world_writable(path: Path) -> bool:
    if sys.platform == "win32":
        return False  # POSIX permission bits are not meaningful on Windows
    info = path.stat()
    if info.st_mode & stat.S_IWOTH:
        return True
    if not info.st_mode & stat.S_IWGRP:
        return False
    # Group write is harmless when the group is the owner's own private group (the default on
    # Ubuntu/Fedora, where the umask is 002): nobody else is in it.
    return not _is_private_group(info.st_gid, info.st_uid)


def _is_private_group(gid: int, uid: int) -> bool:
    try:
        import grp
        import pwd

        user = pwd.getpwuid(uid)
        group = grp.getgrgid(gid)
    except (ImportError, KeyError):
        return False
    return user.pw_gid == gid and not [m for m in group.gr_mem if m != user.pw_name]


def check_policy_directory(directory: Path, workspace_root: Path) -> Path:
    raw = Path(directory)
    if not raw.exists():
        raise PolicyLoadError(f"policy directory {raw} does not exist", rule_id=POLICY_INVALID)
    resolved = raw.resolve()
    if not resolved.is_dir():
        raise PolicyLoadError(f"policy path {raw} is not a directory", rule_id=POLICY_INVALID)
    root = Path(workspace_root).resolve()
    if resolved == root or root in resolved.parents:
        raise PolicyLoadError(
            f"policy directory {resolved} is inside FACTORY_WORKSPACE_ROOT {root}; agents "
            "could reach it",
            rule_id=POLICY_INVARIANT,
        )
    if _group_or_world_writable(resolved):
        raise PolicyLoadError(
            f"policy directory {resolved} is group- or world-writable", rule_id=POLICY_INVARIANT
        )
    return resolved


def _read_policy_file(directory: Path, name: str) -> bytes:
    path = directory / name
    if path.is_symlink():
        raise PolicyLoadError(
            "policy files must not be symlinks", rule_id=POLICY_INVARIANT, file=name
        )
    if not path.exists():
        raise PolicyLoadError("required policy file is missing", rule_id=POLICY_INVALID, file=name)
    if not path.is_file():
        raise PolicyLoadError("not a regular file", rule_id=POLICY_INVALID, file=name)
    if _group_or_world_writable(path):
        raise PolicyLoadError(
            "policy file is group- or world-writable", rule_id=POLICY_INVARIANT, file=name
        )
    size = path.stat().st_size
    if size > MAX_POLICY_FILE_BYTES:
        raise PolicyLoadError(
            f"file is {size} bytes (limit {MAX_POLICY_FILE_BYTES})",
            rule_id=POLICY_INVALID,
            file=name,
        )
    try:
        return path.read_bytes()
    except OSError as exc:
        raise PolicyLoadError(
            f"cannot read file: {exc.strerror}", rule_id=POLICY_INVALID, file=name
        ) from None


def _parse(raw: bytes, name: str) -> dict[str, Any]:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise PolicyLoadError(
            "file is not valid UTF-8", rule_id=POLICY_INVALID, file=name
        ) from None
    tree = parse_yaml(text, file=name)
    assert_no_forbidden_keys(tree, file=name)
    return tree


#: The command contexts whose executables the stack registry's toolchains extend: the repository's
#: own checks, and what the coding agent is asked to allow in its shell.
TOOLCHAIN_CONTEXTS: tuple[str, ...] = ("validation", "agent_shell")


def with_toolchain_executables(tree: dict[str, Any]) -> dict[str, Any]:
    """``tree`` (the parsed security policy) plus the executables of the registered toolchains
    (``sandbox/toolchains``) in ``TOOLCHAIN_CONTEXTS``.

    Merged *before* validation, so the policy model (and its hash) is the effective one and the
    deny-list (``commands.denied_executables``) applies to them like to any other: a toolchain that
    asks for ``bash`` makes the load fail, it is never silently dropped. A malformed tree is left
    for the validation to report.
    """
    try:
        extra = get_registry().executables()
    except StackRegistryError as exc:
        raise PolicyLoadError(
            f"the stack registry cannot be loaded: {exc}", rule_id=POLICY_INVALID
        ) from None
    contexts = (tree.get("commands") or {}).get("contexts") if isinstance(tree, dict) else None
    if not isinstance(contexts, dict):
        return tree
    for name in TOOLCHAIN_CONTEXTS:
        context = contexts.get(name)
        if not isinstance(context, dict):
            continue
        allowed = context.get("allowed_executables")
        if isinstance(allowed, list):
            context["allowed_executables"] = [*allowed, *(e for e in extra if e not in allowed)]
    return tree


def load_policy(
    directory: Path | str | None = None, *, workspace_root: Path | str | None = None
) -> LoadedPolicy:
    """Load and validate the three policy files. Raises ``PolicyLoadError`` on any problem."""
    root = Path(workspace_root) if workspace_root is not None else default_workspace_root()
    resolved = check_policy_directory(Path(directory) if directory else default_policy_dir(), root)

    raw = {name: _read_policy_file(resolved, name) for name in POLICY_FILES}
    security = validate_model(
        SecurityPolicy,
        with_toolchain_executables(_parse(raw[SECURITY_FILE], SECURITY_FILE)),
        file=SECURITY_FILE,
    )
    retry = validate_model(RetryPolicy, _parse(raw[RETRY_FILE], RETRY_FILE), file=RETRY_FILE)
    approval = validate_model(
        ApprovalPolicy, _parse(raw[APPROVAL_FILE], APPROVAL_FILE), file=APPROVAL_FILE
    )

    fingerprint = PolicyFingerprint(
        sha256=canonical_hash({"security": security, "retry": retry, "approval": approval}),
        files=MappingProxyType(
            {name: hashlib.sha256(data).hexdigest() for name, data in raw.items()}
        ),
        loaded_at=datetime.now(UTC),
    )
    return LoadedPolicy(
        directory=resolved,
        security=security,
        retry=retry,
        approval=approval,
        fingerprint=fingerprint,
    )


__all__ = [
    "APPROVAL_FILE",
    "LoadedPolicy",
    "POLICY_FILES",
    "PolicyFingerprint",
    "RETRY_FILE",
    "SECURITY_FILE",
    "StrictSafeLoader",
    "with_toolchain_executables",
    "load_policy",
    "parse_yaml",
]
