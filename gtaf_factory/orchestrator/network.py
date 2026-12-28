"""The network monitor, built from the application's settings.

``gtaf_factory.factory_common.network`` waits for the connection when a call fails because the machine went
offline. This module decides *how*: whether it is switched on, how the backoff grows, how long it
may last, and which hosts stand for "the internet works" (the language-model host, the GitLab host
and any the operator listed). The front ends call ``install_network_monitor`` once at start-up.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from gtaf_factory.database.config import Settings
from gtaf_factory.database.config import settings as default_settings
from gtaf_factory.factory_common.network import DEFAULT_PROBES, NetworkMonitor, set_monitor
from gtaf_factory.factory_common.redaction import get_logger

logger = get_logger(__name__)


def _host_port(value: str) -> tuple[str, int] | None:
    """``host``, ``host:port`` or a URL as a (host, port) pair; None when it names no host."""
    text = value.strip()
    if not text:
        return None
    parts = urlsplit(text if "//" in text else f"//{text}")
    if not parts.hostname:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    return parts.hostname, port or (80 if parts.scheme == "http" else 443)


def probe_hosts(
    app: Settings = default_settings, *, gitlab_url: str | None = None
) -> tuple[tuple[str, int], ...]:
    """The hosts that, if any one is reachable, mean the machine is online."""
    candidates = [
        *DEFAULT_PROBES,
        _host_port(app.reviewer_llm_base_url),
        _host_port(gitlab_url or ""),
        *(_host_port(item) for item in app.network_probe_hosts.split(",")),
    ]
    hosts: list[tuple[str, int]] = []
    for candidate in candidates:
        if candidate is not None and candidate not in hosts:
            hosts.append(candidate)
    return tuple(hosts)


def _env_gitlab_url() -> str | None:
    try:
        from gtaf_factory.integrations.gitlab.config import GitLabSettings

        return GitLabSettings().gitlab_url
    except Exception:  # noqa: BLE001 - GitLab not configured: the other hosts still decide
        return None


def build_network_monitor(
    app: Settings = default_settings, *, gitlab_url: str | None = None
) -> NetworkMonitor:
    return NetworkMonitor(
        probe_hosts(app, gitlab_url=gitlab_url if gitlab_url is not None else _env_gitlab_url()),
        enabled=app.network_wait_enabled,
        base_delay=max(0.1, app.network_wait_base_seconds),
        max_delay=max(app.network_wait_base_seconds, app.network_wait_max_delay_seconds),
        max_total=max(0.0, app.network_wait_max_total_seconds),
    )


def install_network_monitor(app: Settings = default_settings) -> NetworkMonitor:
    """Make the process wait for the network the way the settings say. Call once at start-up."""
    monitor = build_network_monitor(app)
    set_monitor(monitor)
    logger.info(
        "network wait %s (probes: %s)",
        "on" if monitor.enabled else "off",
        ", ".join(f"{h}:{p}" for h, p in monitor.probes),
    )
    return monitor
