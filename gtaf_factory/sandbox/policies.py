"""``SandboxPolicy``: the typed ceiling every run is checked against.

A plain pydantic model with no I/O, so a later policy layer can populate it from
YAML. The defaults are the most restrictive values: no network, read-only
``.git``, no secrets allowed in, bridge networking disabled.
"""

from __future__ import annotations

import enum
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from gtaf_factory.factory_common.home import factory_home
from gtaf_factory.factory_common.paths import DEFAULT_WORKSPACE_ROOT
from gtaf_factory.policy_engine.credentials import PLACEHOLDER_VALUE
from gtaf_factory.policy_engine.invariants import (
    ALWAYS_DENIED_ENV_PREFIXES_FOR_SANDBOX,
    ALWAYS_DENIED_ENV_SUBSTRINGS_FOR_SANDBOX,
    MIN_FORBIDDEN_FILE_PATTERNS,
    SECRET_LOOKING_ENV_SUBSTRINGS,
)
from gtaf_factory.sandbox.errors import invalid_input, policy_violation
from gtaf_factory.stacks import get_registry

#: Only the last resort: the image the stack registry's default bundle builds is what is used
#: (``default_image``), so a new image version needs one edit, in sandbox/bundles/default.
FALLBACK_IMAGE = "ai-factory-sandbox:0.6.0"


def default_image() -> str:
    return get_registry().default_image() or FALLBACK_IMAGE


DEFAULT_IMAGE = default_image()
IMAGE_LABEL = "ai-factory.sandbox.image"
# An image that keeps a package cache says so: ``<name>:<path>:<VARIABLE>`` (sandbox.mounts).
CACHE_LABEL = "ai-factory.sandbox.cache"
CONTAINER_LABEL = "ai-factory.sandbox"
# Preview sessions (the running app of a local copy): a long-lived app container and a gateway.
PREVIEW_SESSION = "preview_session"
SESSION_KIND_LABEL = "ai-factory.kind"
KIND_APP = "preview-session"
KIND_GATEWAY = "preview-gateway"
COPY_ID_LABEL = "ai-factory.copy_id"
GATEWAY_IMAGE_LABEL = "ai-factory.preview-gateway.image"
DEFAULT_GATEWAY_IMAGE = "ai-factory-preview-gateway:0.1.0"
GATEWAY_IMAGE_PREFIX = "ai-factory-preview-gateway:"
GATEWAY_PORT = 8080
PREVIEW_SESSION_HARD_CAP_SECONDS = 28_800
FALLBACK_RUN_ID = 10001

ENV_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]*")
MAX_ENV_VALUE_LENGTH = 8192

# Names that may never enter a container (as env or secret_env), and the
# substrings that mark a plain env name as a secret, are policy invariants.
DENIED_ENV_PREFIXES = ALWAYS_DENIED_ENV_PREFIXES_FOR_SANDBOX
DENIED_ENV_SUBSTRINGS = ALWAYS_DENIED_ENV_SUBSTRINGS_FOR_SANDBOX
SECRET_LOOKING_SUBSTRINGS = SECRET_LOOKING_ENV_SUBSTRINGS
# Set by the runner itself; callers may not override them.
RESERVED_ENV_NAMES: frozenset[str] = frozenset(
    {
        "HOME",
        "TMPDIR",
        "LANG",
        "CI",
        "PATH",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "JAVA_TOOL_OPTIONS",
    }
)

_SIZE_RE = re.compile(r"(?i)\s*(\d+)\s*([bkmg]?)\s*")
_SIZE_FACTORS = {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}


class NetworkMode(enum.StrEnum):
    NONE = "none"
    PROXY = "proxy"
    BRIDGE = "bridge"


def parse_size(value: str | int) -> int:
    """Parse a Docker-style size (``512m``, ``2g``, ``1048576``) into bytes."""
    if isinstance(value, int):
        if value <= 0:
            raise ValueError("size must be positive")
        return value
    match = _SIZE_RE.fullmatch(value)
    if not match or int(match.group(1)) <= 0:
        raise ValueError(f"invalid size {value!r}; use e.g. 512m or 2g")
    return int(match.group(1)) * _SIZE_FACTORS[match.group(2).lower()]


def default_run_ids() -> tuple[int, int]:
    """The service's own uid/gid; 10001 on Windows or when running as root."""
    getuid = getattr(os, "getuid", None)
    getgid = getattr(os, "getgid", None)
    if sys.platform == "win32" or getuid is None or getgid is None:
        return FALLBACK_RUN_ID, FALLBACK_RUN_ID
    uid, gid = getuid(), getgid()
    if uid == 0 or gid == 0:
        return FALLBACK_RUN_ID, FALLBACK_RUN_ID
    return uid, gid


def factory_project_dir() -> Path:
    """The factory's home (the checkout, or the folder holding ``.env``): never mountable."""
    return factory_home()


class SandboxPolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    image: str = Field(default_factory=default_image)
    image_allowed_prefixes: tuple[str, ...] = Field(
        default_factory=lambda: get_registry().image_prefixes()
    )
    workspace_root: Path = Path(DEFAULT_WORKSPACE_ROOT)
    workspace_mount: str = "/workspace"

    memory: str = "2g"
    cpus: float = Field(default=2.0, gt=0)
    pids_limit: int = Field(default=256, gt=0)
    nofile_limit: int = Field(default=1024, gt=0)
    fsize_limit_bytes: int = Field(default=512 * 1024**2, gt=0)
    tmpfs_size: str = "256m"
    tmpfs_noexec: bool = True
    timeout_seconds: int = Field(default=600, gt=0)
    # Default timeout for agent/harness runs (None: same as timeout_seconds).
    agent_timeout_seconds: int | None = Field(default=None, gt=0)
    # Ceilings a SandboxSpec may request up to (None: the default limit is the ceiling).
    memory_ceiling: str | None = None
    cpus_ceiling: float | None = Field(default=None, gt=0)
    timeout_ceiling_seconds: int | None = Field(default=None, gt=0)
    pids_ceiling: int | None = Field(default=None, gt=0)
    max_output_bytes: int = Field(default=1_000_000, gt=0)
    max_workspace_bytes: int = Field(default=6 * 1024**3, gt=0)
    forbidden_file_patterns: tuple[str, ...] = MIN_FORBIDDEN_FILE_PATTERNS
    watchdog_interval_seconds: float = Field(default=5.0, gt=0)
    git_read_only: bool = True

    network_mode: NetworkMode = NetworkMode.NONE
    allow_bridge_network: bool = False
    proxy_network: str = "ai-factory-sandbox-net"
    proxy_url: str = "http://ai-factory-egress-proxy:8888"
    #: The install proxy's npm registry mirror (``http://host:port/``): an install run on the proxy
    #: network talks to it directly instead of through the forward proxy (see
    #: sandbox/proxy/squid.conf.template). None: npm uses the forward proxy.
    npm_registry_url: str | None = None

    # Empty by default: no secret enters a container unless explicitly allowed.
    allowed_secret_env_names: frozenset[str] = frozenset()

    cli_timeout_seconds: float = Field(default=60.0, gt=0)
    run_uid: int | None = None
    run_gid: int | None = None
    # Extra host paths that may never be mounted (the defaults are always applied).
    extra_denied_mount_paths: tuple[Path, ...] = ()

    # Preview sessions. ``local_copy_root`` is the only place outside ``workspace_root`` a mount may
    # come from, and only for the ``preview_session`` context (None: sessions are off). The
    # lifetime has its own ceiling; the coding agent's ceilings are unchanged.
    local_copy_root: Path | None = None
    preview_session_max_seconds: int = Field(
        default=7200, gt=0, le=PREVIEW_SESSION_HARD_CAP_SECONDS
    )
    preview_session_idle_seconds: int = Field(default=900, gt=0)
    preview_gateway_image: str = DEFAULT_GATEWAY_IMAGE
    preview_serve_network: str = "ai-factory-preview-serve-net"
    preview_gateway_egress_network: str = "ai-factory-preview-gateway-egress"

    @field_validator("preview_gateway_image")
    @classmethod
    def _gateway_image(cls, value: str) -> str:
        if not value.startswith(GATEWAY_IMAGE_PREFIX) or any(c.isspace() for c in value):
            raise ValueError(f"the gateway image must start with {GATEWAY_IMAGE_PREFIX}")
        return value

    @field_validator("memory", "tmpfs_size", "memory_ceiling")
    @classmethod
    def _valid_size(cls, value: str | None) -> str | None:
        if value is not None:
            parse_size(value)
        return value

    @field_validator("workspace_mount")
    @classmethod
    def _valid_mount_target(cls, value: str) -> str:
        if not re.fullmatch(r"/[A-Za-z0-9_\-/]+", value) or ".." in value or value == "/":
            raise ValueError("workspace_mount must be a simple absolute container path")
        return value.rstrip("/")

    @field_validator("run_uid", "run_gid")
    @classmethod
    def _non_root(cls, value: int | None) -> int | None:
        if value is not None and value <= 0:
            raise ValueError("the sandbox must never run as root (uid/gid 0)")
        return value

    @field_validator("image_allowed_prefixes")
    @classmethod
    def _non_empty_prefixes(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or any(not p.strip() for p in value):
            raise ValueError("at least one non-empty image prefix is required")
        return value

    @property
    def memory_bytes(self) -> int:
        return parse_size(self.memory)

    @property
    def memory_ceiling_bytes(self) -> int:
        return parse_size(self.memory_ceiling) if self.memory_ceiling else self.memory_bytes

    @property
    def effective_cpus_ceiling(self) -> float:
        return self.cpus_ceiling if self.cpus_ceiling is not None else self.cpus

    @property
    def effective_timeout_ceiling(self) -> int:
        return (
            self.timeout_ceiling_seconds
            if self.timeout_ceiling_seconds is not None
            else self.timeout_seconds
        )

    def resolved_run_ids(self) -> tuple[int, int]:
        uid, gid = default_run_ids()
        return (self.run_uid or uid, self.run_gid or gid)


# ----- env / secret validation ----------------------------------------------------------


def _check_name(name: str, *, kind: str) -> None:
    if not isinstance(name, str) or not ENV_NAME_RE.fullmatch(name):
        raise policy_violation(f"{kind} name must match ^[A-Z_][A-Z0-9_]*$", name=str(name)[:80])
    if name in RESERVED_ENV_NAMES:
        raise policy_violation(f"{kind} name is reserved by the sandbox", name=name)
    if name.startswith(DENIED_ENV_PREFIXES) or any(s in name for s in DENIED_ENV_SUBSTRINGS):
        raise policy_violation(f"{kind} name is always denied", name=name)


def _check_value(name: str, value: str, *, kind: str) -> None:
    if len(value) > MAX_ENV_VALUE_LENGTH or "\x00" in value:
        raise policy_violation(f"{kind} value is too long or contains NUL", name=name)


def validate_env(env: Mapping[str, str]) -> dict[str, str]:
    for name, value in env.items():
        _check_name(name, kind="env")
        # The one exception is the fixed placeholder text (``SECRET_KEY`` a Django test run needs
        # set to something): it cannot carry a real secret, and the policy engine's credential
        # boundary allows exactly this. Names that are always denied stay refused above.
        if any(s in name for s in SECRET_LOOKING_SUBSTRINGS) and value != PLACEHOLDER_VALUE:
            raise policy_violation(
                "env name looks like a secret; pass it through secret_env", name=name
            )
        _check_value(name, value, kind="env")
    return dict(env)


def validate_secret_env(
    secret_env: Mapping[str, SecretStr], policy: SandboxPolicy
) -> dict[str, SecretStr]:
    for name, value in secret_env.items():
        _check_name(name, kind="secret_env")
        if name not in policy.allowed_secret_env_names:
            raise policy_violation("secret_env name is not allowlisted by the policy", name=name)
        if not isinstance(value, SecretStr):
            raise invalid_input("secret_env values must be SecretStr", name=name)
        _check_value(name, value.get_secret_value(), kind="secret_env")
    return dict(secret_env)


def validate_image(image: str, policy: SandboxPolicy) -> str:
    if (
        not isinstance(image, str)
        or not image
        or any(ch.isspace() or ch == "\x00" for ch in image)
        or image.startswith("-")
    ):
        raise policy_violation("invalid image reference", image=str(image)[:200])
    if not image.startswith(policy.image_allowed_prefixes):
        raise policy_violation(
            "image is not in the allowed prefixes",
            image=image,
            allowed=list(policy.image_allowed_prefixes),
        )
    return image
