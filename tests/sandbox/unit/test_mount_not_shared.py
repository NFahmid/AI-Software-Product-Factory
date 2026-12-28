"""Docker Desktop (macOS/Windows) only shares some host paths. When the workspace mount is
refused for that reason the error must say exactly that and name the fix."""

from __future__ import annotations

import subprocess

import pytest

from gtaf_factory.sandbox.docker_cli import DockerCli
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from tests.sandbox.unit.test_cli_integrity_reaper import _Done

UNSHARED = [
    # macOS (Docker Desktop, osxfs/virtiofs file sharing)
    "docker: Error response from daemon: Mounts denied: \nThe path "
    "/tmp/ai-factory-workspaces/wf/run/repo is not shared from the host and is not known to "
    "Docker.\nYou can configure shared paths from Docker -> Preferences... -> Resources -> "
    "File Sharing.",
    # a path the Docker VM cannot see
    'Error response from daemon: invalid mount config for type "bind": bind source path does '
    "not exist: /host_mnt/c/tmp/ai-factory-workspaces/wf/run/repo",
    # Hyper-V backend on Windows
    "Error response from daemon: Drive has not been shared",
]


def failing(monkeypatch, stderr: str) -> None:
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Done(125, "", stderr))


@pytest.mark.parametrize("stderr", UNSHARED)
@pytest.mark.parametrize("args", [["start", "c"], ["create", "--name", "x", "image"]])
def test_an_unshared_workspace_path_is_reported_as_such(monkeypatch, stderr, args):
    failing(monkeypatch, stderr)
    with pytest.raises(SandboxError) as exc:
        DockerCli().run(args)
    err = exc.value
    assert err.category is SandboxFailureCategory.DOCKER_FAILURE
    assert "not shared with docker" in err.message.lower()
    assert "FACTORY_WORKSPACE_ROOT" in err.message
    assert "home directory" in err.message
    assert stderr.split("\n")[0][:40] in err.details["stderr"]  # the raw reason is kept


@pytest.mark.parametrize("args", [["info"], ["logs", "c"], ["rm", "-f", "c"]])
def test_other_commands_do_not_get_the_mount_hint(monkeypatch, args):
    failing(monkeypatch, UNSHARED[0])
    with pytest.raises(SandboxError) as exc:
        DockerCli().run(args)
    assert "FACTORY_WORKSPACE_ROOT" not in exc.value.message


def test_unrelated_create_failures_keep_the_plain_message(monkeypatch):
    failing(monkeypatch, "Error response from daemon: Conflict. The container name is in use")
    with pytest.raises(SandboxError) as exc:
        DockerCli().run(["create", "--name", "x", "image"])
    assert "FACTORY_WORKSPACE_ROOT" not in exc.value.message
