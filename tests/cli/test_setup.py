"""``factory setup``: each step is checked, and only what is wrong is fixed. Docker and the machine
are a fake ``Host``; nothing here starts a container."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gtaf_factory.cli import setup as cli_setup
from gtaf_factory.cli.setup import (
    GiB,
    Host,
    SetupContext,
    comment_out,
    exit_code,
    render,
    run_setup,
    stale_image_pins,
)
from gtaf_factory.stacks import get_registry

DEFAULT = get_registry().default_image()


class FakeHost(Host):
    def __init__(
        self,
        *,
        docker: bool = True,
        daemon: bool = True,
        memory: int = 16 * GiB,
        free: int = 100 * GiB,
        database: bool = True,
        network: bool = True,
        image: bool = True,
    ) -> None:
        self.docker, self.daemon, self.memory, self.free = docker, daemon, memory, free
        self.database, self.network, self.image = database, network, image
        self.ran: list[list[str]] = []

    def which(self, name: str) -> str | None:
        return "/usr/bin/docker" if self.docker else None

    def run(self, argv: Sequence[str], *, timeout: float = 120.0) -> tuple[int, str]:
        self.ran.append(list(argv))
        words = list(argv)
        if words[1:2] == ["info"]:
            return (0, f"29.0.1|{self.memory}") if self.daemon else (1, "Cannot connect")
        if words[1:3] == ["network", "inspect"]:
            return (0, "") if self.network else (1, "no such network")
        if words[1:3] == ["image", "inspect"]:
            return (0, "") if self.image else (1, "no such image")
        if words[1:2] == ["compose"]:
            if "up" in words and any(w.endswith("sandbox-proxy.yml") for w in words):
                self.network = True
            elif "up" in words:
                self.database = True
            return 0, ""
        if "alembic" in words:
            return 0, ""
        return 1, "unexpected"

    def stream(self, argv: Sequence[str], on_line: Callable[[str], None]) -> int:
        self.ran.append(list(argv))
        self.image = True
        return 0

    def free_bytes(self, path: Path) -> int:
        return self.free

    def reachable(self, host: str, port: int) -> bool:
        return self.database


def context(
    tmp_path: Path, host: FakeHost, *, fix: bool = True, env: str | None = ""
) -> SetupContext:
    (tmp_path / ".env.example").write_text("OPENROUTER_API_KEY=\n", encoding="utf-8")
    if env is not None:
        (tmp_path / ".env").write_text(env, encoding="utf-8")
    return SetupContext(root=tmp_path, host=host, fix=fix, say=lambda line: None)


def status(results, name: str) -> str:
    return next(r.status for r in results if r.name == name)


def test_a_ready_machine_changes_nothing(tmp_path: Path) -> None:
    host = FakeHost()
    results = run_setup(context(tmp_path, host))
    assert exit_code(results) == 0
    assert {r.status for r in results} == {"ok"}
    assert not any("up" in call for call in host.ran if call[1:2] == ["compose"])


def test_a_missing_docker_stops_with_what_to_do(tmp_path: Path) -> None:
    results = run_setup(context(tmp_path, FakeHost(docker=False)))
    assert [r.status for r in results] == ["fail"] and "install Docker" in results[0].hint
    assert exit_code(results) == 1


def test_a_stopped_daemon_is_told_to_start_docker(tmp_path: Path) -> None:
    results = run_setup(context(tmp_path, FakeHost(daemon=False)))
    assert "daemon is not running" in results[0].detail and exit_code(results) == 1


def test_too_little_memory_fails_and_a_little_less_than_android_wants_warns(tmp_path: Path) -> None:
    assert status(run_setup(context(tmp_path, FakeHost(memory=2 * GiB))), "docker memory") == "fail"
    assert status(run_setup(context(tmp_path, FakeHost(memory=6 * GiB))), "docker memory") == "warn"


def test_the_memory_gate_can_be_lowered_on_a_shared_host_but_never_silently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = FakeHost(memory=int(3.8 * GiB))
    assert status(run_setup(context(tmp_path, host)), "docker memory") == "fail"

    monkeypatch.setenv(cli_setup.MIN_MEMORY_ENV, "3.5")
    assert status(run_setup(context(tmp_path, host)), "docker memory") == "warn"

    monkeypatch.setenv(cli_setup.MIN_MEMORY_ENV, "3.9")  # still above what the host has
    assert status(run_setup(context(tmp_path, host)), "docker memory") == "fail"


@pytest.mark.parametrize("value", ["", "abc", "0", "0.5", "4", "8", "-1"])
def test_a_bad_memory_override_keeps_the_default_gate(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(cli_setup.MIN_MEMORY_ENV, value)

    assert cli_setup.min_docker_memory() == 4 * GiB


def test_the_override_can_come_from_the_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(cli_setup.MIN_MEMORY_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(f"{cli_setup.MIN_MEMORY_ENV}=3.5\n", encoding="utf-8")

    assert cli_setup.min_docker_memory() == int(3.5 * GiB)


def test_little_free_disk_is_reported(tmp_path: Path) -> None:
    assert status(run_setup(context(tmp_path, FakeHost(free=3 * GiB))), "disk") == "fail"
    assert status(run_setup(context(tmp_path, FakeHost(free=15 * GiB))), "disk") == "warn"


def test_a_missing_env_is_created_from_the_example(tmp_path: Path) -> None:
    host = FakeHost()
    results = run_setup(context(tmp_path, host, env=None))
    assert status(results, ".env") == "fixed"
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "OPENROUTER_API_KEY=\n"


def test_stale_image_pins_are_commented_out_and_nothing_else_changes(tmp_path: Path) -> None:
    text = (
        "# keep\nDATABASE_URL=postgresql://x\nSANDBOX_IMAGE=ai-factory-sandbox:0.5.0\n"
        "ENGINEERING_SANDBOX_IMAGE=ai-factory-sandbox:0.5.0\n"
        "SANDBOX_IMAGE_ALLOWED_PREFIXES=ai-factory-sandbox:\nOTHER=1\n"
    )
    env = tmp_path / ".env"
    (tmp_path / ".env.example").write_text("", encoding="utf-8")
    env.write_text(text, encoding="utf-8")
    assert stale_image_pins(env, DEFAULT) == [
        "SANDBOX_IMAGE",
        "ENGINEERING_SANDBOX_IMAGE",
        "SANDBOX_IMAGE_ALLOWED_PREFIXES",
    ]
    results = run_setup(
        SetupContext(root=tmp_path, host=FakeHost(), fix=True, say=lambda line: None)
    )
    assert status(results, "image pins") == "fixed"
    after = env.read_text(encoding="utf-8").splitlines()
    assert after[:2] == ["# keep", "DATABASE_URL=postgresql://x"] and after[-1] == "OTHER=1"
    assert all(line.startswith("# (factory setup") for line in after[2:5])
    assert stale_image_pins(env, DEFAULT) == []


def test_a_pin_that_matches_the_registry_is_left_alone(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text(f"SANDBOX_IMAGE={DEFAULT}\n", encoding="utf-8")
    assert stale_image_pins(env, DEFAULT) == []
    comment_out(env, [])
    assert env.read_text(encoding="utf-8") == f"SANDBOX_IMAGE={DEFAULT}\n"


def test_the_database_proxies_and_image_are_started_when_missing(tmp_path: Path) -> None:
    host = FakeHost(database=False, network=False, image=False)
    results = run_setup(context(tmp_path, host))
    assert status(results, "database") == "fixed"
    assert status(results, "migrations") == "ok"
    assert status(results, "egress proxies") == "fixed"
    assert status(results, "sandbox image") == "fixed"
    assert exit_code(results) == 0
    built = [c for c in host.ran if c[:2] == ["docker", "build"]]
    assert built and DEFAULT in " ".join(built[0])


def test_check_mode_reports_and_changes_nothing(tmp_path: Path) -> None:
    host = FakeHost(database=False, network=False, image=False)
    results = run_setup(context(tmp_path, host, fix=False, env=None))
    assert {r.status for r in results} >= {"warn"}
    assert not (tmp_path / ".env").exists()
    assert not any(c[1:2] == ["compose"] or c[:2] == ["docker", "build"] for c in host.ran)
    assert host.ran and not any("alembic" in c for c in host.ran)


def test_render_shows_the_hint_of_a_problem() -> None:
    from gtaf_factory.cli.setup import Result

    lines = render(
        [Result("docker", "fail", "not running", "start it"), Result("disk", "ok", "9 GiB")]
    )
    assert lines == ["FAIL  docker: not running", "      start it", "ok    disk: 9 GiB"]


def test_the_command_is_registered_and_reports(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from gtaf_factory.cli.app import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_setup, "Host", lambda: FakeHost(docker=False))
    (tmp_path / ".env.example").write_text("", encoding="utf-8")
    outcome = CliRunner().invoke(app, ["setup", "--check"])
    assert outcome.exit_code == 1
    assert "docker command was not found" in outcome.output and "Not ready" in outcome.output
