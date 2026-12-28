"""The sandbox image as the coding agent uses it (real Docker; skipped without the image).

The general containment checks (no network, limits, timeout kills the container, ...) live in
``test_containment.py``; these cover what the OpenCode run additionally relies on.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.docker


def sh(script: str) -> list[str]:
    return ["sh", "-c", script]


def test_the_image_carries_the_agent_and_its_toolchain(run_sandbox) -> None:
    result, _, _ = run_sandbox(
        sh(
            "opencode --version; rg --version | head -n 1; git --version; python --version; "
            "pytest --version; id -u; echo AUTOUPDATE=$OPENCODE_DISABLE_AUTOUPDATE"
        )
    )
    lines = result.stdout.splitlines()

    assert result.exit_code == 0, result.stderr
    assert lines[0].count(".") == 2  # an OpenCode version such as 1.18.15
    assert lines[1].startswith("ripgrep") and lines[2].startswith("git version")
    assert lines[3].startswith("Python 3.") and lines[4].startswith("pytest ")
    assert lines[5] != "0"  # never root
    assert lines[6] == "AUTOUPDATE=true"  # the agent does not try to update itself


def test_host_secrets_are_not_inherited(run_sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITLAB_WRITE_TOKEN", "canary-gitlab-write-token-1234")
    monkeypatch.setenv("DATABASE_URL", "postgresql://canary-user:canary-pass@db/x")
    result, _, _ = run_sandbox(sh("env"))

    assert result.exit_code == 0
    assert "canary" not in result.stdout and "GITLAB_" not in result.stdout
    assert "DATABASE_URL" not in result.stdout


def test_only_the_workspace_is_visible(run_sandbox) -> None:
    result, _, _ = run_sandbox(
        sh("ls /workspace; ls /; test -e /workspace/../etc/passwd && echo x")
    )

    assert "README.md" in result.stdout and "app.py" in result.stdout
    assert "workspaces" not in result.stdout and "Users" not in result.stdout
