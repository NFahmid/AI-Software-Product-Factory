"""``SandboxSettings`` (env / .env) and ``build_sandbox_policy``.

Security values come from the policy files through the policy engine. The
``SANDBOX_*`` environment variables may only *tighten* them (the smaller value
wins) and still supply deployment-specific values such as the image name, the
proxy URL and the workspace root. An unset variable means "no tightening".
"""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from gtaf_factory.factory_common.paths import DEFAULT_WORKSPACE_ROOT
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.sandbox.policies import NetworkMode, SandboxPolicy, default_image, parse_size
from gtaf_factory.stacks import get_registry

# none is the tightest mode, bridge the loosest.
_NETWORK_RANK = {NetworkMode.NONE: 0, NetworkMode.PROXY: 1, NetworkMode.BRIDGE: 2}
NO_SECRETS = "NONE"


class SandboxSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
    )

    # Deployment-specific values.
    sandbox_image: str = Field(default_factory=lambda: default_image())
    # Comma-separated: the default is every image the stack registry (sandbox/bundles) builds.
    sandbox_image_allowed_prefixes: str = Field(
        default_factory=lambda: ",".join(get_registry().image_prefixes())
    )
    sandbox_workspace_mount: str = "/workspace"
    sandbox_allow_bridge_network: bool = False
    sandbox_proxy_network: str = "ai-factory-sandbox-net"
    sandbox_proxy_url: str = "http://ai-factory-egress-proxy:8888"
    #: The npm registry mirror of the install proxy (set for install runners only).
    sandbox_npm_registry: str | None = None
    # Read by the proxy sidecar (docker compose); must be a subset of the policy's
    # egress_allowlist (the self-check warns otherwise).
    sandbox_egress_allowlist: str = "openrouter.ai"
    sandbox_run_uid: int | None = Field(default=None, gt=0)
    sandbox_run_gid: int | None = Field(default=None, gt=0)
    sandbox_fsize_limit_bytes: int = Field(default=512 * 1024**2, gt=0)
    sandbox_tmpfs_noexec: bool = True
    #: Keep the dependency folders a repository's install fills (node_modules, .pydeps) on Docker
    #: volumes per workspace instead of the host folder (sandbox/deps.py). Off: the old way.
    sandbox_dependency_volumes: bool = True
    sandbox_watchdog_interval_seconds: float = Field(default=5.0, gt=0)
    factory_workspace_root: str = DEFAULT_WORKSPACE_ROOT  # shared with GitLab

    # Preview sessions (the running app of a local copy). Off unless enabled; the root is the
    # local copy root the factory itself uses (LOCAL_COPY_ROOT), resolved by the caller.
    local_preview_app_enabled: bool = False
    local_copy_root_path: str | None = None
    preview_session_max_seconds: int = Field(default=7200, gt=0, le=28_800)
    preview_session_idle_seconds: int = Field(default=900, gt=0)
    preview_gateway_image: str = "ai-factory-preview-gateway:0.1.0"
    preview_serve_network: str = "ai-factory-preview-serve-net"
    preview_gateway_egress_network: str = "ai-factory-preview-gateway-egress"

    # Optional tightening of policy values (None = use the policy value).
    sandbox_memory: str | None = None
    sandbox_cpus: float | None = Field(default=None, gt=0)
    sandbox_pids_limit: int | None = Field(default=None, gt=0)
    sandbox_nofile_limit: int | None = Field(default=None, gt=0)
    sandbox_tmpfs_size: str | None = None
    sandbox_timeout_seconds: int | None = Field(default=None, gt=0)
    sandbox_max_output_bytes: int | None = Field(default=None, gt=0)
    sandbox_max_workspace_bytes: int | None = Field(default=None, gt=0)
    sandbox_git_read_only: bool | None = None
    sandbox_network_mode: NetworkMode | None = None
    # Comma-separated subset of the policy's sandbox secret names; "NONE" allows none.
    sandbox_allowed_secret_env_names: str | None = None
    sandbox_cli_timeout_seconds: float | None = Field(default=None, gt=0)

    @field_validator("sandbox_memory", "sandbox_tmpfs_size")
    @classmethod
    def _size(cls, value: str | None) -> str | None:
        if value is not None:
            parse_size(value)
        return value

    @staticmethod
    def csv(value: str) -> list[str]:
        return [part.strip() for part in value.split(",") if part.strip()]


def _min_size(policy_value: str, env_value: str | None) -> str:
    if env_value is not None and parse_size(env_value) < parse_size(policy_value):
        return env_value
    return policy_value


def _min(policy_value: int, env_value: int | None) -> int:
    return policy_value if env_value is None else min(policy_value, env_value)


def build_sandbox_policy(engine: PolicyEngine, settings: SandboxSettings) -> SandboxPolicy:
    """The ``SandboxPolicy`` for this deployment: policy values, tightened by env."""
    base = engine.sandbox_baseline()
    s = settings

    timeout_ceiling = _min(base.timeout_ceiling_seconds, s.sandbox_timeout_seconds)
    network = NetworkMode(base.default_network_mode)
    if s.sandbox_network_mode is not None and (
        _NETWORK_RANK[s.sandbox_network_mode] < _NETWORK_RANK[network]
    ):
        network = s.sandbox_network_mode

    secrets = set(base.allowed_secret_env_names)
    if s.sandbox_allowed_secret_env_names is not None:
        requested = s.sandbox_allowed_secret_env_names.strip()
        secrets &= set() if requested.upper() == NO_SECRETS else set(s.csv(requested))

    cli_timeout = float(base.docker_cli_timeout_seconds)
    if s.sandbox_cli_timeout_seconds is not None:
        cli_timeout = min(cli_timeout, s.sandbox_cli_timeout_seconds)

    return SandboxPolicy(
        image=s.sandbox_image,
        image_allowed_prefixes=tuple(s.csv(s.sandbox_image_allowed_prefixes)),
        workspace_root=Path(s.factory_workspace_root),
        workspace_mount=s.sandbox_workspace_mount,
        memory=_min_size(base.memory, s.sandbox_memory),
        memory_ceiling=_min_size(base.memory_ceiling, s.sandbox_memory),
        cpus=min(base.cpus, s.sandbox_cpus) if s.sandbox_cpus else base.cpus,
        cpus_ceiling=min(base.cpus_ceiling, s.sandbox_cpus)
        if s.sandbox_cpus
        else base.cpus_ceiling,
        pids_limit=_min(base.pids, s.sandbox_pids_limit),
        pids_ceiling=_min(base.pids_ceiling, s.sandbox_pids_limit),
        nofile_limit=_min(base.nofile, s.sandbox_nofile_limit),
        fsize_limit_bytes=s.sandbox_fsize_limit_bytes,
        tmpfs_size=_min_size(base.tmpfs_size, s.sandbox_tmpfs_size),
        tmpfs_noexec=s.sandbox_tmpfs_noexec,
        timeout_seconds=min(base.validation_timeout_seconds, timeout_ceiling),
        agent_timeout_seconds=min(base.agent_timeout_seconds, timeout_ceiling),
        timeout_ceiling_seconds=timeout_ceiling,
        max_output_bytes=_min(base.max_output_bytes, s.sandbox_max_output_bytes),
        max_workspace_bytes=_min(base.max_workspace_bytes, s.sandbox_max_workspace_bytes),
        forbidden_file_patterns=base.forbidden_file_patterns,
        watchdog_interval_seconds=s.sandbox_watchdog_interval_seconds,
        git_read_only=base.git_read_only or bool(s.sandbox_git_read_only),
        network_mode=network,
        allow_bridge_network=s.sandbox_allow_bridge_network,
        proxy_network=s.sandbox_proxy_network,
        proxy_url=s.sandbox_proxy_url,
        npm_registry_url=s.sandbox_npm_registry,
        allowed_secret_env_names=frozenset(secrets),
        cli_timeout_seconds=cli_timeout,
        run_uid=s.sandbox_run_uid,
        run_gid=s.sandbox_run_gid,
        local_copy_root=(
            Path(s.local_copy_root_path)
            if s.local_preview_app_enabled and s.local_copy_root_path
            else None
        ),
        preview_session_max_seconds=s.preview_session_max_seconds,
        preview_session_idle_seconds=s.preview_session_idle_seconds,
        preview_gateway_image=s.preview_gateway_image,
        preview_serve_network=s.preview_serve_network,
        preview_gateway_egress_network=s.preview_gateway_egress_network,
    )
