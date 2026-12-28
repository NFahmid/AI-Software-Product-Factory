"""Opening the install proxy to the registries a repository needs, without a person.

The hosts come from the toolchain files (never from the repository), are added to what the proxy
already allows (nothing removed), and only the proxy container is recreated, in the compose project
it was started in. Docker is faked: the tests check the commands and the environment handed to it.
"""

from __future__ import annotations

import json
import subprocess
from typing import Any

from gtaf_factory.orchestrator.environment.install_proxy import (
    PROXY_CONTAINER,
    ensure_for_install_commands,
    ensure_registries,
    registries_for_commands,
)


class FakeDocker:
    def __init__(self, allowed: str | None, *, compose_exit: int = 0) -> None:
        self.allowed = allowed  # None: the proxy container does not exist
        self.compose_exit = compose_exit
        self.calls: list[tuple[list[str], dict[str, str] | None]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((argv, kwargs.get("env")))
        if argv[1] == "inspect":
            if self.allowed is None:
                return subprocess.CompletedProcess(argv, 1, "", "No such object")
            info = {
                "Config": {
                    "Env": [
                        f"EGRESS_ALLOWLIST={self.allowed}",
                        "EGRESS_MIRRORS=8889=registry.npmjs.org",
                        "PATH=/bin",
                    ],
                    "Labels": {
                        "com.docker.compose.project": "ai-factory-sandbox-proxy",
                        "com.docker.compose.project.config_files": "/x/compose.yml",
                    },
                }
            }
            return subprocess.CompletedProcess(argv, 0, json.dumps([info]), "")
        if argv[1] == "compose":
            if self.compose_exit == 0:
                env = kwargs["env"]
                self.allowed = env["PREVIEW_EGRESS_ALLOWLIST"]
            return subprocess.CompletedProcess(argv, self.compose_exit, "", "boom")
        raise AssertionError(argv)

    @property
    def compose_calls(self) -> list[list[str]]:
        return [argv for argv, _ in self.calls if argv[1] == "compose"]


def test_the_registries_come_from_the_toolchain_of_the_install_command() -> None:
    hosts = registries_for_commands(
        ["pip install --user --no-compile -r requirements.txt", "npm ci"]
    )

    assert hosts == {
        "pypi.org",
        "files.pythonhosted.org",
        "registry.npmjs.org",
        "registry.yarnpkg.com",
        "binaries.prisma.sh",
    }


def test_missing_hosts_are_added_to_what_the_proxy_already_allows() -> None:
    docker = FakeDocker("registry.npmjs.org,pub.dev,internal.example.org")

    update = ensure_registries(
        {"pypi.org", "files.pythonhosted.org", "registry.npmjs.org"}, docker="docker", run=docker
    )

    assert update.ok and update.changed
    assert update.added == ("files.pythonhosted.org", "pypi.org")
    [compose] = docker.compose_calls
    assert compose[:4] == ["docker", "compose", "-p", "ai-factory-sandbox-proxy"]
    assert compose[-4:] == ["up", "-d", "--no-deps", PROXY_CONTAINER]  # only the proxy
    env = next(env for argv, env in docker.calls if argv[1] == "compose")
    assert env is not None
    assert set(env["PREVIEW_EGRESS_ALLOWLIST"].split(",")) == {
        "registry.npmjs.org",
        "pub.dev",
        "internal.example.org",  # an operator's own host is kept
        "pypi.org",
        "files.pythonhosted.org",
    }
    assert env["PREVIEW_EGRESS_MIRRORS"] == "8889=registry.npmjs.org"  # the mirror stays


def test_nothing_is_recreated_when_every_host_is_already_allowed() -> None:
    docker = FakeDocker("registry.npmjs.org,registry.yarnpkg.com,binaries.prisma.sh,pub.dev")

    update = ensure_for_install_commands(["npm ci"], docker="docker", run=docker)

    assert update.ok and not update.changed and docker.compose_calls == []


def test_a_proxy_that_is_not_running_is_reported_not_started_blindly() -> None:
    docker = FakeDocker(None)

    update = ensure_registries({"pypi.org"}, docker="docker", run=docker)

    assert not update.ok and "is not running" in (update.problem or "")
    assert docker.compose_calls == []


def test_a_failed_recreate_is_reported() -> None:
    docker = FakeDocker("registry.npmjs.org", compose_exit=1)

    update = ensure_registries({"pypi.org"}, docker="docker", run=docker)

    assert not update.ok and "exited 1" in (update.problem or "")


def test_something_that_is_not_a_host_name_is_refused() -> None:
    docker = FakeDocker("registry.npmjs.org")

    update = ensure_registries({"evil.example.org,pypi.org"}, docker="docker", run=docker)

    assert not update.ok and docker.calls == []
