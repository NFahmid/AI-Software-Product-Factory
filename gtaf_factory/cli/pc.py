"""``factory pc``: run the heavy steps on your own PC while the workflows stay on the shared server.

The shared server is small. When a build or test run there is stopped for lack of memory, a person
can move the run to their PC: ``factory pc connect`` checks the PC, opens an SSH tunnel to the
server's database and starts the normal ``factory`` menu here. Workflows, artefacts and decisions
stay in the server's database, so a workflow started on the server can be resumed on the PC.
Everything the sandbox runs (installs, tests, builds, the coding agent) then uses this PC's Docker.

Nothing on the PC is exposed to the server: the tunnel goes from the PC to the server, only to the
database port, and closes when the menu closes. The PC keeps using its own settings file for the
model key and the GitLab tokens.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy.engine import make_url

from gtaf_factory.cli.setup import (
    Host,
    Result,
    SetupContext,
    check_disk,
    check_docker,
)

DEFAULT_SERVER_ENV = "/etc/gtaf-factory/env"
DEFAULT_REMOTE_DB_PORT = 15432
DEFAULT_LOCAL_DB_PORT = 25432
TUNNEL_WAIT_SECONDS = 15.0


class PcError(Exception):
    """Something that stops the move to this PC, said in words a person can act on."""


@dataclass
class PcContext:
    server: str
    root: Path
    host: Host = field(default_factory=Host)
    say: Callable[[str], None] = print
    server_env: str = DEFAULT_SERVER_ENV
    remote_db_port: int = DEFAULT_REMOTE_DB_PORT
    local_db_port: int = DEFAULT_LOCAL_DB_PORT
    ssh: str = "ssh"


# ----- checks ------------------------------------------------------------------------------------


def check_ssh(ctx: PcContext) -> Result:
    if ctx.host.which(ctx.ssh) is None:
        return Result(
            "ssh",
            "fail",
            "no `ssh` command on this PC",
            "install the OpenSSH client (Windows: Settings > Optional features > OpenSSH Client)",
        )
    code, out = ctx.host.run(
        [ctx.ssh, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", ctx.server, "true"], timeout=30
    )
    if code != 0:
        return Result(
            "server",
            "fail",
            f"cannot log in to {ctx.server} without a password prompt",
            "check `ssh " + ctx.server + "` works with your key, then try again",
        )
    return Result("server", "ok", f"logged in to {ctx.server}")


def check_pc(ctx: PcContext) -> list[Result]:
    """Docker running with enough memory, free disk, ssh and the server: the PC's side of the job."""
    setup_ctx = SetupContext(root=ctx.root, host=ctx.host, fix=False, say=ctx.say)
    results = list(check_docker(setup_ctx))
    results.append(check_disk(setup_ctx))
    results.append(check_ssh(ctx))
    return results


# ----- the database on the server ----------------------------------------------------------------


def parse_env_value(text: str, key: str) -> str | None:
    for line in text.splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and name.strip() == key:
            return value.strip().strip("'\"")
    return None


def fetch_database_url(ctx: PcContext) -> str:
    """The server's DATABASE_URL, read over SSH and never printed."""
    code, out = ctx.host.run(
        [
            ctx.ssh,
            "-o",
            "BatchMode=yes",
            ctx.server,
            f"sudo -n grep -E '^DATABASE_URL=' {ctx.server_env}",
        ],
        timeout=30,
    )
    value = parse_env_value(out, "DATABASE_URL") if code == 0 else None
    if not value:
        raise PcError(
            f"could not read DATABASE_URL from {ctx.server_env} on {ctx.server}. "
            "Pass it with --database-url instead (the address the server's database uses)."
        )
    return value


def tunnel_url(database_url: str, local_port: int) -> str:
    """The same database address, but through the tunnel on this PC."""
    url = make_url(database_url).set(host="127.0.0.1", port=local_port)
    return url.render_as_string(hide_password=False)


def tunnel_command(ctx: PcContext) -> list[str]:
    return [
        ctx.ssh,
        "-N",
        "-o",
        "BatchMode=yes",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ServerAliveInterval=30",
        "-L",
        f"127.0.0.1:{ctx.local_db_port}:127.0.0.1:{ctx.remote_db_port}",
        ctx.server,
    ]


def port_in_use(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def open_tunnel(ctx: PcContext) -> subprocess.Popen[bytes]:
    if port_in_use(ctx.local_db_port):
        raise PcError(
            f"port {ctx.local_db_port} on this PC is already in use. "
            "Close what uses it or choose another with --local-port."
        )
    process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        tunnel_command(ctx),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    deadline = time.monotonic() + TUNNEL_WAIT_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            error = (process.stderr.read().decode(errors="replace") if process.stderr else "")[:300]
            raise PcError(f"the SSH tunnel to {ctx.server} did not start: {error.strip()}")
        if port_in_use(ctx.local_db_port):
            return process
        time.sleep(0.3)
    process.terminate()
    raise PcError(f"the SSH tunnel to {ctx.server} did not open within {TUNNEL_WAIT_SECONDS:.0f}s")


def close_tunnel(process: subprocess.Popen[bytes]) -> None:
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()


def schema_problem(database_url: str) -> str | None:
    """None when the database is at the schema this installed version expects, else a sentence."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, text

    from gtaf_factory.cli.setup import ALEMBIC_INI

    head = ScriptDirectory.from_config(Config(str(ALEMBIC_INI))).get_current_head()
    try:
        engine = create_engine(database_url)
        with engine.connect() as connection:
            current = connection.execute(text("select version_num from alembic_version")).scalar()
        engine.dispose()
    except Exception as exc:  # noqa: BLE001 - any failure is reported, not raised
        return f"the server's database did not answer through the tunnel ({type(exc).__name__})"
    if current != head:
        return (
            f"the server's database is at schema {current} but this PC's factory expects {head}. "
            "Install the same version as the server (`pip install -U` the same wheel) and retry."
        )
    return None


# ----- the session -------------------------------------------------------------------------------


def child_environment(database_url: str, base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    env["DATABASE_URL"] = database_url
    return env


def child_command(extra: Sequence[str]) -> list[str]:
    return [
        sys.executable,
        "-c",
        "from gtaf_factory.cli.entry import main; main()",
        *extra,
    ]


def confirmation_text(ctx: PcContext) -> str:
    return (
        "Docker will run the sandbox on THIS PC and use its memory and disk while the workflow "
        f"runs. The workflows stay on {ctx.server}. Do you confirm that Docker Desktop (or Docker "
        "Engine) is installed and running here, with the memory and disk listed above?"
    )
