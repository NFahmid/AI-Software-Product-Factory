"""Start-up check for preview sessions (the running app of a local copy). Fails closed.

A session needs the gateway image, the internal serve network and the ordinary gateway-egress
network. When anything is missing or wrong the feature turns itself off with the reason (the
factory still starts, and nothing is weakened to make it work): a serve network that is not
``--internal`` would give the untrusted dev server a route out, so it is a refusal, not a warning.
"""

from __future__ import annotations

from typing import Any, Protocol

from gtaf_factory.sandbox.errors import SandboxError
from gtaf_factory.sandbox.policies import GATEWAY_IMAGE_LABEL, SandboxPolicy

COMPOSE_HINT = "docker compose -f sandbox/proxy/docker-compose.sandbox-proxy.yml up -d"


class _Inspects(Protocol):
    def inspect_image(self, image: str) -> dict[str, Any] | None: ...
    def inspect_network(self, name: str) -> dict[str, Any] | None: ...


def preview_session_problem(cli: _Inspects, policy: SandboxPolicy) -> str | None:
    """Why preview sessions cannot run on this machine, or ``None`` when they can."""
    if policy.local_copy_root is None:
        return "the local copy root is not set"
    try:
        image = cli.inspect_image(policy.preview_gateway_image)
        labels = ((image or {}).get("Config") or {}).get("Labels") or {}
        if image is None or labels.get(GATEWAY_IMAGE_LABEL) != "true":
            return (
                f"the gateway image {policy.preview_gateway_image} is not built "
                "(sandbox/preview_gateway/build_image.sh)"
            )
        serve = cli.inspect_network(policy.preview_serve_network)
        if serve is None:
            return f"the network {policy.preview_serve_network} does not exist ({COMPOSE_HINT})"
        if serve.get("Internal") is not True:
            return (
                f"the network {policy.preview_serve_network} is not an internal network; "
                "the app would have a route out"
            )
        egress = cli.inspect_network(policy.preview_gateway_egress_network)
        if egress is None:
            return (
                f"the network {policy.preview_gateway_egress_network} does not exist "
                f"({COMPOSE_HINT})"
            )
        if egress.get("Internal") is True:
            return (
                f"the network {policy.preview_gateway_egress_network} is internal; the "
                "gateway's port could not be reached"
            )
    except SandboxError as exc:
        return f"Docker is not usable: {exc.message}"
    return None


__all__ = ["preview_session_problem"]
