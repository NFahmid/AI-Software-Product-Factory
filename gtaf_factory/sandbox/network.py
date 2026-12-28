"""Network-mode resolution. Fails closed: never falls back to a more open mode."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import SplitResult, urlsplit

from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.sandbox.errors import policy_violation
from gtaf_factory.sandbox.policies import NetworkMode, SandboxPolicy

logger = get_logger(__name__)

_NETWORK_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}")
NO_PROXY_VALUE = "localhost,127.0.0.1"


class _InspectsNetworks(Protocol):
    def inspect_network(self, name: str) -> dict[str, object] | None: ...


@dataclass(frozen=True)
class NetworkPlan:
    mode: NetworkMode
    docker_network: str  # value for ``--network``
    env: dict[str, str] = field(default_factory=dict)


def jvm_proxy_options(proxy: SplitResult, no_proxy: str) -> str:
    """The JVM's own proxy settings for the install proxy.

    Java tools do not read ``HTTP_PROXY`` / ``HTTPS_PROXY``: Maven, Gradle and sbt fetch nothing
    through the install proxy unless the JVM is told about it, and then fail with "unknown host" or
    "no plugin found for prefix" (the first Maven stack failed exactly so, its error hidden behind
    an unrelated jansi warning). ``JAVA_TOOL_OPTIONS`` is read by every JVM the install starts,
    forked build workers included. It is set only on the proxy network, only for the install
    steps that have it, from the same proxy URL the other variables use.
    """
    host = proxy.hostname or ""
    port = proxy.port or 80
    hosts = "|".join(h for h in no_proxy.split(",") if h)
    return (
        f"-Dhttp.proxyHost={host} -Dhttp.proxyPort={port} "
        f"-Dhttps.proxyHost={host} -Dhttps.proxyPort={port} "
        f"-Dhttp.nonProxyHosts={hosts}"
    )


def resolve_network(
    mode: NetworkMode, policy: SandboxPolicy, cli: _InspectsNetworks
) -> NetworkPlan:
    if mode is NetworkMode.NONE:
        return NetworkPlan(mode=mode, docker_network="none")

    if mode is NetworkMode.BRIDGE:
        if not policy.allow_bridge_network:
            raise policy_violation(
                "bridge networking is disabled; set SANDBOX_ALLOW_BRIDGE_NETWORK=true (dev only)"
            )
        logger.warning(
            "SANDBOX BRIDGE NETWORK IN USE: the container has unrestricted egress. "
            "Development/debugging only."
        )
        return NetworkPlan(mode=mode, docker_network="bridge")

    if mode is NetworkMode.PROXY:
        name = policy.proxy_network
        if not _NETWORK_NAME_RE.fullmatch(name) or name in {"host", "bridge", "none", "default"}:
            raise policy_violation("invalid proxy network name", network=name)
        parts = urlsplit(policy.proxy_url)
        if parts.scheme != "http" or not parts.hostname or parts.username or parts.password:
            raise policy_violation("proxy URL must be http://host:port without credentials")
        info = cli.inspect_network(name)
        if info is None:
            raise policy_violation("proxy network does not exist", network=name)
        if info.get("Internal") is not True:
            raise policy_violation(
                "proxy network is not an --internal network; refusing to run", network=name
            )
        no_proxy = NO_PROXY_VALUE
        mirror: dict[str, str] = {}
        if policy.npm_registry_url:
            # npm through a forward proxy opens a tunnel per download and outgrows its memory;
            # the install proxy's registry mirror is reached directly on the same internal network
            # and forwards only to the npm registry. Every lock-file host is sent there.
            mirror_parts = urlsplit(policy.npm_registry_url)
            if (
                mirror_parts.scheme != "http"
                or not mirror_parts.hostname
                or mirror_parts.username
                or mirror_parts.password
            ):
                raise policy_violation("npm registry mirror must be http://host:port/")
            no_proxy = f"{NO_PROXY_VALUE},{mirror_parts.hostname}"
            mirror = {
                "NPM_CONFIG_REGISTRY": policy.npm_registry_url,
                "NPM_CONFIG_REPLACE_REGISTRY_HOST": "always",
            }
        env = {
            "JAVA_TOOL_OPTIONS": jvm_proxy_options(parts, no_proxy),
            "HTTP_PROXY": policy.proxy_url,
            "HTTPS_PROXY": policy.proxy_url,
            "http_proxy": policy.proxy_url,
            "https_proxy": policy.proxy_url,
            "NO_PROXY": no_proxy,
            "no_proxy": no_proxy,
            **mirror,
        }
        return NetworkPlan(mode=mode, docker_network=name, env=env)

    raise policy_violation("unknown network mode", mode=str(mode))


def resolve_serve_network(
    mode: NetworkMode, policy: SandboxPolicy, cli: _InspectsNetworks
) -> NetworkPlan:
    """The network of a preview session's app container. ``none`` (no egress at all) joins the
    internal serve network; ``proxy`` the same internal proxy network as the visual check. Bridge
    is never an option for a container that stays up for hours."""
    if mode is NetworkMode.BRIDGE:
        raise policy_violation("a preview session never gets bridge networking")
    if mode is NetworkMode.PROXY:
        return resolve_network(mode, policy, cli)
    name = policy.preview_serve_network
    if not _NETWORK_NAME_RE.fullmatch(name) or name in {"host", "bridge", "none", "default"}:
        raise policy_violation("invalid serve network name", network=name)
    info = cli.inspect_network(name)
    if info is None:
        raise policy_violation("serve network does not exist", network=name)
    if info.get("Internal") is not True:
        raise policy_violation("serve network is not an --internal network", network=name)
    return NetworkPlan(mode=NetworkMode.NONE, docker_network=name)


def parse_network_inspect(stdout: str) -> dict[str, object] | None:
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    if isinstance(data, list):
        data = data[0] if data else None
    return data if isinstance(data, dict) else None
