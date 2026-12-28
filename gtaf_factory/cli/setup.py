"""``factory setup``: get a PC that has only Docker and the factory installed ready to run.

One command in place of the README's manual steps. Each step is checked first and only fixed when it
is wrong, so running it twice changes nothing the second time:

1. Docker is running, with enough memory and the host has enough free disk (an Android or Flutter
   image is several GB; Gradle needs about 8 GB given to Docker);
2. ``.env`` exists (copied from ``.env.example``; the keys and tokens are left for the person) and
   does not pin a sandbox image the stack registry has moved past (that is how a stale ``0.5.0`` in
   ``.env`` broke runs against the ``0.6.0`` the code expects);
3. PostgreSQL is up and its tables are migrated;
4. the sandbox's egress proxies and networks are up;
5. the default sandbox image is built. The images of a repository's own stacks (Node, Python,
   Flutter, Android) are built the first time a repository that needs them is connected.

``--check`` reports and changes nothing. Everything runs through an injectable ``Host`` so the
decisions can be tested without Docker.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from gtaf_factory.factory_common.home import ENV_FILE_ENV, PACKAGE_DIR, env_file_path

GiB = 1024**3
MIN_DOCKER_MEMORY = 4 * GiB
#: Lowers the Docker-memory gate (GiB, e.g. 3.5) on a shared host that cannot give Docker 4 GiB.
MIN_MEMORY_ENV = "FACTORY_MIN_DOCKER_MEMORY_GIB"
RECOMMENDED_DOCKER_MEMORY = 8 * GiB
MIN_FREE_DISK = 8 * GiB
RECOMMENDED_FREE_DISK = 25 * GiB
PROXY_COMPOSE = PACKAGE_DIR / "sandbox" / "proxy" / "docker-compose.sandbox-proxy.yml"
ENV_EXAMPLE = PACKAGE_DIR / "resources" / "env.example"
POSTGRES_COMPOSE = PACKAGE_DIR / "resources" / "docker-compose.postgres.yml"
ALEMBIC_INI = PACKAGE_DIR / "alembic.ini"
PROXY_NETWORK = "ai-factory-sandbox-net"
#: ``.env`` keys that pin an image; the registry says which image the code expects.
IMAGE_KEYS = ("ENGINEERING_SANDBOX_IMAGE", "SANDBOX_IMAGE", "SANDBOX_IMAGE_ALLOWED_PREFIXES")
DEFAULT_DATABASE_URL = "postgresql+psycopg://gtaf:gtaf@127.0.0.1:5432/gtaf_product_factory"


def _from_env_file(name: str) -> str:
    """``name`` from the ``.env`` in the current folder (the environment is checked first)."""
    try:
        for line in env_file_path().read_text(encoding="utf-8").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and key == name:
                return value.strip().strip("\"'")
    except OSError:
        pass
    return ""


def min_docker_memory() -> int:
    """The Docker-memory gate in bytes: 4 GiB, or the lower ``FACTORY_MIN_DOCKER_MEMORY_GIB``.

    The override can only lower the gate, and not below 1 GiB; anything else (text, 0, a value above
    4) is ignored and the default stays, so a typo never disables the check.
    """
    raw = os.environ.get(MIN_MEMORY_ENV, "").strip() or _from_env_file(MIN_MEMORY_ENV)
    try:
        gib = float(raw)
    except ValueError:
        return MIN_DOCKER_MEMORY
    if not 1 <= gib < MIN_DOCKER_MEMORY / GiB:
        return MIN_DOCKER_MEMORY
    return int(gib * GiB)


@dataclass(frozen=True)
class Result:
    name: str
    status: str  # "ok" | "fixed" | "warn" | "fail"
    detail: str = ""
    hint: str = ""


class Host:
    """What setup needs from the machine; replaced in tests."""

    def which(self, name: str) -> str | None:
        return shutil.which(name)

    def run(self, argv: Sequence[str], *, timeout: float = 120.0) -> tuple[int, str]:
        try:
            done = subprocess.run(  # noqa: S603 - fixed argv, no shell
                list(argv),
                capture_output=True,
                text=True,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 1, str(exc)
        return done.returncode, (done.stdout or "") + (done.stderr or "")

    def stream(self, argv: Sequence[str], on_line: Callable[[str], None]) -> int:
        try:
            process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
                list(argv),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
        except OSError as exc:
            on_line(str(exc))
            return 1
        assert process.stdout is not None
        for line in process.stdout:
            on_line(line.rstrip())
        return process.wait()

    def free_bytes(self, path: Path) -> int:
        probe = path
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        return shutil.disk_usage(probe).free

    def reachable(self, host: str, port: int) -> bool:
        try:
            with socket.create_connection((host, port), timeout=2):
                return True
        except OSError:
            return False


@dataclass
class SetupContext:
    root: Path
    host: Host = field(default_factory=Host)
    fix: bool = True
    say: Callable[[str], None] = print
    docker: str = "docker"
    python: str = sys.executable

    def env_path(self) -> Path:
        """The settings file: ``$GTAF_FACTORY_ENV`` (a shared server's one file), else ``<root>/.env``."""
        configured = os.environ.get(ENV_FILE_ENV, "").strip()
        return Path(configured).expanduser() if configured else self.root / ".env"


# ----- the steps ---------------------------------------------------------------------------------


def check_docker(ctx: SetupContext) -> list[Result]:
    if ctx.host.which(ctx.docker) is None:
        return [
            Result(
                "docker",
                "fail",
                "the docker command was not found",
                "install Docker Desktop (Windows, macOS) or Docker Engine (Linux), then run "
                "`factory setup` again",
            )
        ]
    code, output = ctx.host.run(
        [ctx.docker, "info", "--format", "{{.ServerVersion}}|{{.MemTotal}}"]
    )
    if code != 0 or "|" not in output:
        return [
            Result(
                "docker",
                "fail",
                "the Docker daemon is not running",
                "start Docker Desktop (or `sudo systemctl start docker`) and run `factory setup` "
                "again",
            )
        ]
    version, _, memory_text = output.strip().splitlines()[-1].partition("|")
    results = [Result("docker", "ok", f"Docker {version} is running")]
    try:
        memory = int(memory_text)
    except ValueError:
        memory = 0
    minimum = min_docker_memory()
    if minimum <= memory < MIN_DOCKER_MEMORY:
        # A host that cannot give Docker 4 GiB (a shared server): accepted on purpose, never
        # silently. Reached only when the override lowered the gate.
        results.append(
            Result(
                "docker memory",
                "warn",
                f"Docker has {memory / GiB:.1f} GiB, below the usual "
                f"{MIN_DOCKER_MEMORY // GiB} GiB minimum; accepted because {MIN_MEMORY_ENV} is set",
                "keep the sandbox limits low; a build that needs more will end RESOURCE_LIMIT. "
                "Short of memory? Run the workflow on your own PC: `factory pc connect <server>`",
            )
        )
    elif 0 < memory < minimum:
        results.append(
            Result(
                "docker memory",
                "fail",
                f"Docker has {memory / GiB:.1f} GiB; the sandbox needs at least "
                f"{minimum / GiB:g} GiB",
                "raise it in Docker Desktop > Settings > Resources (WSL 2: `memory=` in "
                "%UserProfile%\\.wslconfig)",
            )
        )
    elif 0 < memory < RECOMMENDED_DOCKER_MEMORY:
        results.append(
            Result(
                "docker memory",
                "warn",
                f"Docker has {memory / GiB:.1f} GiB; Android (Gradle) builds want about 8 GiB",
                "other stacks run fine with this much",
            )
        )
    elif memory:
        results.append(Result("docker memory", "ok", f"{memory / GiB:.1f} GiB for Docker"))
    return results


def check_disk(ctx: SetupContext) -> Result:
    free = ctx.host.free_bytes(ctx.root)
    if free < MIN_FREE_DISK:
        return Result(
            "disk",
            "fail",
            f"{free / GiB:.1f} GiB free; the sandbox images need about 8 GiB to start",
            "free some space (Flutter and Android images are about 3 GiB each)",
        )
    if free < RECOMMENDED_FREE_DISK:
        return Result(
            "disk",
            "warn",
            f"{free / GiB:.1f} GiB free; a repository that uses Flutter or Android needs about "
            "25 GiB for its images and packages",
        )
    return Result("disk", "ok", f"{free / GiB:.0f} GiB free")


def _env_lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines(keepends=True) if path.exists() else []


def stale_image_pins(path: Path, expected_default: str | None) -> list[str]:
    """The ``.env`` lines that pin a sandbox image other than the one the registry expects (or an
    explicit list of allowed prefixes, which hides every stack image added later)."""
    stale: list[str] = []
    for line in _env_lines(path):
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, _, value = text.partition("=")
        key, value = key.strip(), value.strip().strip("'\"")
        if key in ("ENGINEERING_SANDBOX_IMAGE", "SANDBOX_IMAGE") and value != expected_default:
            stale.append(key)
        elif key == "SANDBOX_IMAGE_ALLOWED_PREFIXES":
            stale.append(key)
    return stale


def comment_out(path: Path, keys: Sequence[str]) -> None:
    """Comment out the lines of ``keys`` (the code's default, read from the registry, then applies);
    everything else stays byte for byte. Written atomically."""
    lines = _env_lines(path)
    out: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip()
        if key in keys and not line.lstrip().startswith("#"):
            out.append("# (factory setup: the stack registry decides this) " + line)
        else:
            out.append(line)
    temporary = path.with_name(path.name + ".setup-tmp")
    temporary.write_text("".join(out), encoding="utf-8", newline="")
    os.replace(temporary, path)


def check_env(ctx: SetupContext, expected_default: str | None) -> list[Result]:
    path = ctx.env_path()
    # A template next to the settings file wins (a customised one); else the one shipped in the package.
    example = ctx.root / ".env.example"
    if not example.is_file():
        example = ENV_EXAMPLE
    results: list[Result] = []
    if not path.exists():
        if not example.exists():
            return [
                Result(
                    ".env", "fail", "the packaged env.example is missing", "reinstall the factory"
                )
            ]
        if not ctx.fix:
            return [Result(".env", "warn", "no .env yet", "`factory setup` creates it")]
        shutil.copyfile(example, path)
        results.append(
            Result(
                ".env",
                "fixed",
                "created from the packaged env.example",
                "set OPENROUTER_API_KEY (and the GitLab settings to work on a repository)",
            )
        )
    else:
        results.append(Result(".env", "ok", "found"))
    stale = stale_image_pins(path, expected_default)
    if stale:
        if ctx.fix:
            comment_out(path, stale)
            results.append(
                Result(
                    "image pins",
                    "fixed",
                    f"{', '.join(stale)} no longer pinned in .env: the stack registry names the "
                    f"images ({expected_default})",
                )
            )
        else:
            results.append(
                Result(
                    "image pins",
                    "warn",
                    f"{', '.join(stale)} pin a sandbox image in .env",
                    "`factory setup` removes the pins so the registry's image is used",
                )
            )
    return results


def _postgres_compose(ctx: SetupContext) -> list[str]:
    """``docker compose`` with the checkout's own file, or the packaged one when installed."""
    if (ctx.root / "docker-compose.yml").is_file():
        return [ctx.docker, "compose"]
    return [ctx.docker, "compose", "-p", "gtaf-factory", "-f", str(POSTGRES_COMPOSE)]


def _database_target(ctx: SetupContext) -> tuple[str, int]:
    url = DEFAULT_DATABASE_URL
    for line in _env_lines(ctx.env_path()):
        if line.strip().startswith("DATABASE_URL="):
            url = line.split("=", 1)[1].strip().strip("'\"")
    parts = urlsplit(url.replace("+psycopg", ""))
    return parts.hostname or "127.0.0.1", parts.port or 5432


def check_database(ctx: SetupContext) -> list[Result]:
    host, port = _database_target(ctx)
    results: list[Result] = []
    if ctx.host.reachable(host, port):
        results.append(Result("database", "ok", f"PostgreSQL answers on {host}:{port}"))
    elif not ctx.fix:
        return [Result("database", "warn", f"nothing answers on {host}:{port}", "`factory setup`")]
    elif host not in ("127.0.0.1", "localhost", "::1"):
        return [
            Result(
                "database",
                "fail",
                f"{host}:{port} does not answer and is not this machine's database",
                "start it, or point DATABASE_URL at the factory's own (docker compose up -d)",
            )
        ]
    else:
        code, output = ctx.host.run(_postgres_compose(ctx) + ["up", "-d", "--wait"], timeout=300)
        if code != 0:
            return [
                Result(
                    "database",
                    "fail",
                    _tail(output),
                    "run `docker compose up -d` and read its error",
                )
            ]
        results.append(Result("database", "fixed", "started PostgreSQL (docker compose up -d)"))
    if not ctx.fix:
        return results
    code, output = ctx.host.run(
        [ctx.python, "-m", "alembic", "-c", str(ALEMBIC_INI), "upgrade", "head"], timeout=300
    )
    if code != 0:
        results.append(
            Result(
                "migrations", "fail", _tail(output), "run `alembic upgrade head` and read its error"
            )
        )
    else:
        results.append(Result("migrations", "ok", "tables are up to date"))
    return results


def check_proxies(ctx: SetupContext) -> Result:
    code, _ = ctx.host.run([ctx.docker, "network", "inspect", PROXY_NETWORK])
    if code == 0:
        return Result("egress proxies", "ok", f"the network {PROXY_NETWORK} exists")
    if not ctx.fix:
        return Result("egress proxies", "warn", "not started", "`factory setup` starts them")
    code, output = ctx.host.run(
        [ctx.docker, "compose", "-f", str(PROXY_COMPOSE), "up", "-d", "--build"],
        timeout=600,
    )
    if code != 0:
        return Result("egress proxies", "fail", _tail(output), "see sandbox/proxy/")
    return Result("egress proxies", "fixed", "started the sandbox proxies")


def check_default_image(ctx: SetupContext, image: str | None) -> Result:
    if image is None:
        return Result("sandbox image", "fail", "the stack registry has no default image")
    code, _ = ctx.host.run([ctx.docker, "image", "inspect", image])
    if code == 0:
        return Result("sandbox image", "ok", f"{image} is built")
    if not ctx.fix:
        return Result("sandbox image", "warn", f"{image} is not built", "`factory setup` builds it")
    from gtaf_factory.orchestrator.stacks.images import plan_builds
    from gtaf_factory.stacks import get_registry

    def present(name: str) -> bool:
        return ctx.host.run([ctx.docker, "image", "inspect", name])[0] == 0

    try:
        builds = plan_builds(image, get_registry(), present)
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        return Result("sandbox image", "fail", str(exc))
    for build in builds:
        ctx.say(f"  building {build.image} (a minute or two)...")
        code = ctx.host.stream(build.command(ctx.docker), lambda line: None)
        if code != 0:
            return Result(
                "sandbox image",
                "fail",
                f"the build of {build.image} failed",
                f"run `{' '.join(build.command(ctx.docker))}` to see why",
            )
    return Result("sandbox image", "fixed", f"built {image}")


def _tail(output: str, lines: int = 4) -> str:
    return " | ".join(line.strip() for line in output.strip().splitlines()[-lines:] if line.strip())


def run_setup(ctx: SetupContext) -> list[Result]:
    """Every step in order; a failed Docker step ends the run (the rest needs it)."""
    from gtaf_factory.stacks import get_registry

    expected = get_registry().default_image()
    results = check_docker(ctx)
    if any(r.status == "fail" and r.name == "docker" for r in results):
        return results
    results.append(check_disk(ctx))
    results += check_env(ctx, expected)
    if any(r.status == "fail" for r in results):
        return results
    results += check_database(ctx)
    results.append(check_proxies(ctx))
    results.append(check_default_image(ctx, expected))
    return results


GLYPH = {"ok": "ok   ", "fixed": "fixed", "warn": "warn ", "fail": "FAIL "}


def render(results: Sequence[Result]) -> list[str]:
    lines: list[str] = []
    for result in results:
        lines.append(f"{GLYPH[result.status]} {result.name}: {result.detail}")
        if result.hint and result.status in ("warn", "fail", "fixed"):
            lines.append(f"      {result.hint}")
    return lines


def exit_code(results: Sequence[Result]) -> int:
    return 1 if any(r.status == "fail" for r in results) else 0


__all__ = [
    "Host",
    "Result",
    "SetupContext",
    "check_default_image",
    "check_disk",
    "check_docker",
    "check_env",
    "comment_out",
    "exit_code",
    "render",
    "run_setup",
    "stale_image_pins",
]
