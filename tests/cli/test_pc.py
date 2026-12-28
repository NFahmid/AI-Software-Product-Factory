"""``factory pc``: the PC-side checks, the tunnel address and the child process settings."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from gtaf_factory.cli import pc
from gtaf_factory.cli.setup import Host


class FakeHost(Host):
    def __init__(self, *, ssh: bool = True, login_ok: bool = True, env_output: str = "") -> None:
        self.ssh = ssh
        self.login_ok = login_ok
        self.env_output = env_output
        self.calls: list[list[str]] = []

    def which(self, name: str) -> str | None:
        return f"/usr/bin/{name}" if name != "ssh" or self.ssh else None

    def run(self, argv: Sequence[str], *, timeout: float = 120.0) -> tuple[int, str]:
        self.calls.append(list(argv))
        if argv[-1] == "true":
            return (0, "") if self.login_ok else (255, "Permission denied")
        if "grep" in argv[-1]:
            return (0, self.env_output) if self.env_output else (1, "")
        return 0, ""


def make(host: FakeHost) -> pc.PcContext:
    return pc.PcContext(server="ubuntu@server", root=Path("."), host=host, say=lambda _: None)


def test_parse_env_value_strips_quotes() -> None:
    text = "A=1\nDATABASE_URL='postgresql+psycopg://u:p@127.0.0.1:15432/db'\n"
    assert pc.parse_env_value(text, "DATABASE_URL") == "postgresql+psycopg://u:p@127.0.0.1:15432/db"
    assert pc.parse_env_value(text, "MISSING") is None


def test_tunnel_url_keeps_the_login_and_database_but_not_the_address() -> None:
    url = pc.tunnel_url(
        "postgresql+psycopg://gtaf:secret@10.0.0.5:15432/gtaf_product_factory", 25432
    )
    assert url == "postgresql+psycopg://gtaf:secret@127.0.0.1:25432/gtaf_product_factory"


def test_the_tunnel_only_forwards_the_database_port_on_loopback() -> None:
    cmd = pc.tunnel_command(make(FakeHost()))
    assert cmd[cmd.index("-L") + 1] == "127.0.0.1:25432:127.0.0.1:15432"
    assert "-R" not in cmd  # nothing on this PC is opened to the server
    assert "ExitOnForwardFailure=yes" in cmd


def test_missing_ssh_and_failed_login_are_failures() -> None:
    assert pc.check_ssh(make(FakeHost(ssh=False))).status == "fail"
    assert pc.check_ssh(make(FakeHost(login_ok=False))).status == "fail"
    assert pc.check_ssh(make(FakeHost())).status == "ok"


def test_database_url_is_read_over_ssh() -> None:
    host = FakeHost(env_output="DATABASE_URL=postgresql+psycopg://u:p@127.0.0.1:15432/db\n")
    assert pc.fetch_database_url(make(host)).endswith("/db")


def test_unreadable_database_url_says_how_to_pass_it() -> None:
    with pytest.raises(pc.PcError, match="--database-url"):
        pc.fetch_database_url(make(FakeHost()))


def test_child_gets_the_tunnel_address_over_everything_else() -> None:
    env = pc.child_environment(
        "postgresql://tunnel", {"DATABASE_URL": "postgresql://local", "X": "1"}
    )
    assert env["DATABASE_URL"] == "postgresql://tunnel"
    assert env["X"] == "1"


def test_child_command_starts_the_normal_cli_with_the_given_options() -> None:
    cmd = pc.child_command(["--actor", "me"])
    assert cmd[-2:] == ["--actor", "me"]
    assert "gtaf_factory.cli.entry" in cmd[2]
