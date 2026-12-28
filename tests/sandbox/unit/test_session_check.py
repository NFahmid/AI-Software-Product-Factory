"""The start-up check for preview sessions: it fails closed and says what to do."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from gtaf_factory.sandbox.errors import docker_failure
from gtaf_factory.sandbox.policies import SandboxPolicy
from gtaf_factory.sandbox.session_check import preview_session_problem


class Cli:
    def __init__(self, **networks: Any) -> None:
        self.gateway: dict[str, Any] | None = {
            "Config": {"Labels": {"ai-factory.preview-gateway.image": "true"}}
        }
        self.networks: dict[str, Any] = {
            "ai-factory-preview-serve-net": {"Internal": True},
            "ai-factory-preview-gateway-egress": {"Internal": False},
        }
        self.networks.update(networks)
        self.fail = False

    def inspect_image(self, image: str) -> dict[str, Any] | None:
        if self.fail:
            raise docker_failure("daemon gone")
        return self.gateway

    def inspect_network(self, name: str) -> dict[str, Any] | None:
        return self.networks.get(name)


def policy(tmp_path: Path, **kw: Any) -> SandboxPolicy:
    return SandboxPolicy(workspace_root=tmp_path / "ws", local_copy_root=tmp_path / "c", **kw)


def test_a_complete_setup_has_no_problem(tmp_path: Path) -> None:
    assert preview_session_problem(Cli(), policy(tmp_path)) is None


def test_every_missing_piece_is_named(tmp_path: Path) -> None:
    assert "not set" in preview_session_problem(Cli(), SandboxPolicy())
    cli = Cli()
    cli.gateway = None
    assert "gateway image" in preview_session_problem(cli, policy(tmp_path))
    cli.gateway = {"Config": {"Labels": {}}}
    assert "gateway image" in preview_session_problem(cli, policy(tmp_path))
    assert "does not exist" in preview_session_problem(
        Cli(**{"ai-factory-preview-serve-net": None}), policy(tmp_path)
    )
    assert "does not exist" in preview_session_problem(
        Cli(**{"ai-factory-preview-gateway-egress": None}), policy(tmp_path)
    )


def test_a_serve_network_that_is_not_internal_is_a_refusal(tmp_path: Path) -> None:
    cli = Cli(**{"ai-factory-preview-serve-net": {"Internal": False}})
    assert "route out" in preview_session_problem(cli, policy(tmp_path))


def test_an_internal_egress_network_would_not_work(tmp_path: Path) -> None:
    cli = Cli(**{"ai-factory-preview-gateway-egress": {"Internal": True}})
    assert "internal" in preview_session_problem(cli, policy(tmp_path))


def test_docker_being_down_is_a_reason_not_a_crash(tmp_path: Path) -> None:
    cli = Cli()
    cli.fail = True
    assert "Docker is not usable" in preview_session_problem(cli, policy(tmp_path))
