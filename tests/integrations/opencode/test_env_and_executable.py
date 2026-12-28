from __future__ import annotations

import sys
from pathlib import Path

import pytest

from gtaf_factory.integrations.opencode.env import build_env, secret_values
from gtaf_factory.integrations.opencode.executable import (
    ExecutableNotFoundError,
    resolve_executable,
)


def test_build_env_only_passes_the_allowlist_and_the_provider_key() -> None:
    source = {
        "PATH": "/bin",
        "HOME": "/home/x",
        "OPENROUTER_API_KEY": "sk-secret-value",
        "ANTHROPIC_API_KEY": "other-key",
        "GITLAB_WRITE_TOKEN": "glpat-xxxxxxxxxxxx",
        "DATABASE_URL": "postgresql://u:p@h/db",
        "RANDOM": "x",
    }
    env = build_env(source)
    assert env["PATH"] == "/bin" and env["HOME"] == "/home/x"
    assert env["OPENROUTER_API_KEY"] == "sk-secret-value"
    assert not {"ANTHROPIC_API_KEY", "GITLAB_WRITE_TOKEN", "DATABASE_URL", "RANDOM"} & set(env)


def test_build_env_forwards_a_custom_provider_key_and_skips_empty_values() -> None:
    env = build_env({"MY_KEY": "v", "PATH": "", "HOME": "/h"}, api_key_vars=["MY_KEY"])
    assert env == {"MY_KEY": "v", "HOME": "/h"}


def test_secret_values_picks_only_the_key_variables() -> None:
    env = {"PATH": "/bin", "OPENROUTER_API_KEY": "abc12345"}
    assert secret_values(env, ["OPENROUTER_API_KEY"]) == ["abc12345"]
    assert secret_values(env, ["OTHER"]) == []


def test_resolve_finds_a_plain_executable(tmp_path: Path) -> None:
    name = "opencode.exe" if sys.platform == "win32" else "opencode"
    binary = tmp_path / name
    binary.write_text("")
    binary.chmod(0o755)
    assert Path(resolve_executable("opencode", {"PATH": str(tmp_path)})) == binary


def test_resolve_missing_raises(tmp_path: Path) -> None:
    with pytest.raises(ExecutableNotFoundError, match="not found"):
        resolve_executable("opencode", {"PATH": str(tmp_path)})


@pytest.mark.skipif(sys.platform != "win32", reason="batch shims only exist on Windows")
def test_resolve_prefers_native_exe_over_cmd_shim(tmp_path: Path) -> None:
    (tmp_path / "opencode.cmd").write_text("@echo off")
    native = tmp_path / "node_modules" / "opencode-ai" / "bin" / "opencode.exe"
    native.parent.mkdir(parents=True)
    native.write_text("")
    assert Path(resolve_executable("opencode", {"PATH": str(tmp_path)})) == native


@pytest.mark.skipif(sys.platform != "win32", reason="batch shims only exist on Windows")
def test_resolve_refuses_a_bare_cmd_shim(tmp_path: Path) -> None:
    (tmp_path / "opencode.cmd").write_text("@echo off")
    with pytest.raises(ExecutableNotFoundError, match="cmd.exe"):
        resolve_executable("opencode", {"PATH": str(tmp_path)})
