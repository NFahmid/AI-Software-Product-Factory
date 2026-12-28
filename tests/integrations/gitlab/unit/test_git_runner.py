from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from pydantic import SecretStr

from gtaf_factory.integrations.gitlab.errors import FailureCategory, GitLabIntegrationError
from gtaf_factory.integrations.gitlab.git_runner import (
    ALLOWED_SUBCOMMANDS,
    GitRunner,
    classify_git_failure,
)
from tests.integrations.gitlab.unit.conftest import READ_TOKEN, git


class _Done:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


@pytest.fixture
def capture(monkeypatch):
    calls: list[dict] = []

    def fake_run(command, **kwargs):
        calls.append({"command": command, **kwargs})
        # While the "process" runs the askpass helper must exist.
        env = kwargs["env"]
        if "GIT_ASKPASS" in env:
            calls[-1]["askpass_existed"] = Path(env["GIT_ASKPASS"]).exists()
            calls[-1]["askpass_path"] = env["GIT_ASKPASS"]
        return _Done()

    monkeypatch.setattr("subprocess.run", fake_run)
    return calls


def run(runner, args, tmp_path, **kw):
    return runner.run(args, cwd=tmp_path, scratch_dir=tmp_path / "scratch", **kw)


# ----- allowlist / forbidden args ---------------------------------------------------------


def test_allowed_subcommands_pass_validation():
    for sub in sorted(ALLOWED_SUBCOMMANDS - {"config", "remote", "update-ref", "reset"}):
        cmd = GitRunner().build_command([sub])
        assert sub in cmd


def test_disallowed_subcommands():
    for args in [
        ["reset", "--hard"],
        ["merge", "x"],
        ["rebase", "x"],
        ["pull"],
        ["gc"],
        ["submodule", "update"],
        ["filter-branch"],
        ["-c", "core.sshCommand=evil", "status"],
        ["--exec-path=/x", "status"],
        ["!ls"],
        [""],
        [],
        ["Push"],
    ]:
        with pytest.raises(GitLabIntegrationError) as exc:
            GitRunner().build_command(args)
        assert exc.value.category is FailureCategory.POLICY_VIOLATION


def test_forbidden_arguments():
    for args in [
        ["push", "--force", "origin", "HEAD:refs/heads/x"],
        ["push", "-f", "origin", "HEAD:refs/heads/x"],
        ["push", "-uf", "origin", "HEAD:refs/heads/x"],
        ["push", "--force-with-lease", "origin", "x"],
        ["push", "--force-with-lease=x:y", "origin", "x"],
        ["push", "--force-if-includes", "origin", "x"],
        ["push", "--mirror", "origin"],
        ["push", "--all", "origin"],
        ["push", "--tags", "origin"],
        ["push", "--prune", "origin"],
        ["push", "--delete", "origin", "x"],
        ["push", "-d", "origin", "x"],
        ["push", "-D", "origin", "x"],
        ["push", "origin", "+HEAD:refs/heads/x"],
        ["push", "origin", ":refs/heads/x"],
        ["push", "--receive-pack=evil", "origin", "x"],
        ["push", "--exec=evil", "origin", "x"],
        ["fetch", "--upload-pack=evil", "origin"],
        ["clone", "--upload-pack", "evil", "u"],
        ["ls-remote", "--upload-pack=evil", "origin"],
        ["branch", "-d", "x"],
        ["branch", "-D", "x"],
        ["branch", "--delete", "x"],
        ["checkout", "-f", "x"],
        ["switch", "--force", "x"],
        ["diff", "--force"],
    ]:
        with pytest.raises(GitLabIntegrationError) as exc:
            GitRunner().build_command(args)
        assert exc.value.category is FailureCategory.POLICY_VIOLATION


def test_config_and_remote_are_restricted():
    for args in [
        ["config", "user.name", "x"],  # no --local
        ["config", "--global", "--local", "user.name", "x"],
        ["config", "--system", "--local", "user.name", "x"],
        ["config", "--local", "--file", "/x", "user.name", "x"],
        ["config", "--local", "core.sshCommand", "evil"],
        ["config", "--local", "alias.x", "!evil"],
        ["config", "--local", "core.hooksPath", "/x"],
        ["remote", "add", "evil", "https://evil.example/x.git"],
        ["remote", "set-url", "origin", "https://evil.example/x.git"],
        ["remote", "remove", "origin"],
    ]:
        with pytest.raises(GitLabIntegrationError) as exc:
            GitRunner().build_command(args)
        assert exc.value.category is FailureCategory.POLICY_VIOLATION


def test_safe_config_and_remote_allowed():
    GitRunner().build_command(["config", "--local", "user.name", "bot"])
    GitRunner().build_command(["config", "--local", "--get", "remote.origin.url"])
    GitRunner().build_command(["remote", "get-url", "origin"])


def test_push_with_explicit_refspec_and_set_upstream_allowed():
    cmd = GitRunner().build_command(["push", "--set-upstream", "origin", "HEAD:refs/heads/x"])
    assert "--recurse-submodules=no" in cmd


# ----- hardening / environment ------------------------------------------------------------


def test_hardening_flags_and_no_shell(tmp_path, capture):
    run(GitRunner(timeout_seconds=12), ["clone", "u", "d"], tmp_path)
    call = capture[0]
    command = call["command"]
    assert isinstance(command, list) and call.get("shell") is not True
    assert call["timeout"] == 12
    for flag in ("core.hooksPath=/dev/null", "protocol.file.allow=never", "core.fsmonitor=false"):
        assert flag in command
    assert "--no-recurse-submodules" in command
    assert command.index("clone") < command.index("--no-recurse-submodules")


def test_local_transport_flag_changes_only_file_protocol(tmp_path, capture):
    run(GitRunner(allow_local_transport=True), ["status"], tmp_path)
    assert "protocol.file.allow=user" in capture[0]["command"]
    assert "protocol.ext.allow=never" in capture[0]["command"]


def test_minimal_environment(tmp_path, capture, monkeypatch):
    monkeypatch.setenv("SOME_PARENT_SECRET", "leak-me")
    monkeypatch.setenv("GITLAB_READ_TOKEN", "leak-me-too")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "leak-me-three")
    run(GitRunner(), ["status"], tmp_path)
    env = capture[0]["env"]
    assert "SOME_PARENT_SECRET" not in env and "GITLAB_READ_TOKEN" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert env["LANG"] == "C"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert "GIT_ASKPASS" not in env  # no credential supplied
    assert (
        Path(env["HOME"]).is_relative_to((tmp_path / "scratch").resolve())
        or str(tmp_path / "scratch") in env["HOME"]
    )


def test_askpass_created_private_and_removed(tmp_path, capture):
    run(GitRunner(), ["ls-remote", "origin"], tmp_path, credential=SecretStr(READ_TOKEN))
    call = capture[0]
    assert call["askpass_existed"] is True
    assert not Path(call["askpass_path"]).exists()
    assert list((tmp_path / "scratch").iterdir()) == []  # whole per-call dir removed
    assert call["env"]["FACTORY_GIT_ASKPASS_TOKEN"] == READ_TOKEN


def test_token_only_in_private_env_var(tmp_path, capture):
    run(
        GitRunner(),
        ["push", "--set-upstream", "origin", "HEAD:refs/heads/x"],
        tmp_path,
        credential=SecretStr(READ_TOKEN),
    )
    call = capture[0]
    assert all(READ_TOKEN not in part for part in call["command"])
    leaking = [k for k, v in call["env"].items() if READ_TOKEN in v]
    assert leaking == ["FACTORY_GIT_ASKPASS_TOKEN"]


def test_askpass_removed_even_when_git_fails(tmp_path, monkeypatch):
    monkeypatch.setattr("subprocess.run", lambda *a, **k: _Done(1, "", "fatal: boom"))
    with pytest.raises(GitLabIntegrationError):
        run(GitRunner(), ["fetch"], tmp_path, credential=SecretStr(READ_TOKEN))
    assert list((tmp_path / "scratch").iterdir()) == []


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX sh")
def test_askpass_script_answers_prompts(tmp_path):
    path = GitRunner._write_askpass(tmp_path)
    env = {**os.environ, "FACTORY_GIT_ASKPASS_TOKEN": "tok-123"}

    def ask(prompt):
        return subprocess.run(
            ["sh", path.as_posix(), prompt], env=env, capture_output=True, text=True
        )

    assert ask("Username for 'https://gitlab.com': ").stdout.strip() == "oauth2"
    assert ask("Password for 'https://oauth2@gitlab.com': ").stdout.strip() == "tok-123"
    assert ask("Something else").returncode != 0
    assert "tok-123" not in path.read_text()


# ----- timeout / error mapping ------------------------------------------------------------


def test_timeout_maps_to_timeout(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise subprocess.TimeoutExpired(cmd="git", timeout=1)

    monkeypatch.setattr("subprocess.run", boom)
    with pytest.raises(GitLabIntegrationError) as exc:
        run(GitRunner(timeout_seconds=1), ["fetch"], tmp_path)
    assert exc.value.category is FailureCategory.TIMEOUT and exc.value.retryable


def test_missing_git_executable(tmp_path):
    with pytest.raises(GitLabIntegrationError) as exc:
        run(GitRunner(git_executable="definitely-not-git-xyz"), ["status"], tmp_path)
    assert exc.value.category is FailureCategory.GIT_COMMAND_FAILED


def test_error_category_mapping():
    for stderr, category in [
        ("fatal: Authentication failed for 'https://gitlab.com/x.git/'", "GITLAB_AUTH_FAILURE"),
        ("remote: HTTP Basic: Access denied", "GITLAB_AUTH_FAILURE"),
        (
            "fatal: could not read Username for 'https://gitlab.com': terminal prompts disabled",
            "GITLAB_AUTH_FAILURE",
        ),
        ("fatal: unable to access: The requested URL returned error: 403", "PERMISSION_DENIED"),
        (
            "remote: GitLab: You are not allowed to push code to protected branches",
            "PERMISSION_DENIED",
        ),
        (
            "remote: The project you were looking for could not be found",
            "REPOSITORY_NOT_FOUND",
        ),
        ("fatal: repository 'https://gitlab.com/x/y.git/' not found", "REPOSITORY_NOT_FOUND"),
        ("fatal: Remote branch nope not found in upstream origin", "REPOSITORY_NOT_FOUND"),
        ("fatal: couldn't find remote ref refs/heads/nope", "REPOSITORY_NOT_FOUND"),
        (" ! [rejected]  HEAD -> x (non-fast-forward)", "GIT_CONFLICT"),
        (
            "error: failed to push some refs ... hint: Updates were rejected (fetch first)",
            "GIT_CONFLICT",
        ),
        ("CONFLICT (content): Merge conflict in a.txt", "GIT_CONFLICT"),
        ("fatal: unable to access 'x': Could not resolve host: gitlab.com", "NETWORK_ERROR"),
        ("fatal: unable to access 'x': Failed to connect to gitlab.com port 443", "NETWORK_ERROR"),
        (
            "error: RPC failed; HTTP 502 curl 22 The requested URL returned error: 502",
            "NETWORK_ERROR",
        ),
        ("fatal: pathspec 'x' did not match any file(s)", "GIT_COMMAND_FAILED"),
        ("fatal: could not create work tree dir 'x': Permission denied", "GIT_COMMAND_FAILED"),
        ("", "GIT_COMMAND_FAILED"),
    ]:
        assert classify_git_failure(stderr).value == category


def test_failing_command_raises_mapped_error(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "subprocess.run", lambda *a, **k: _Done(128, "", "fatal: Authentication failed for 'x'")
    )
    with pytest.raises(GitLabIntegrationError) as exc:
        run(GitRunner(), ["fetch"], tmp_path)
    assert exc.value.category is FailureCategory.GITLAB_AUTH_FAILURE
    assert exc.value.details["returncode"] == 128


def test_output_truncated(tmp_path, monkeypatch):
    monkeypatch.setattr("subprocess.run", lambda *a, **k: _Done(0, "x" * 5000, ""))
    res = run(GitRunner(), ["log"], tmp_path, max_output_bytes=100)
    assert res.stdout_truncated and len(res.stdout) < 200


# ----- real git (no network) --------------------------------------------------------------


def test_real_clone_leaves_no_token_in_git_config(tmp_path, remote):
    runner = GitRunner(allow_local_transport=True)
    dest = tmp_path / "clone"
    runner.run(
        ["clone", "--single-branch", "--branch", "main", remote.as_uri(), str(dest)],
        cwd=tmp_path,
        scratch_dir=tmp_path / "scratch",
        credential=SecretStr(READ_TOKEN),
    )
    assert READ_TOKEN not in (dest / ".git" / "config").read_text()
    assert (dest / "README.md").exists()


def test_real_clone_blocks_file_protocol_by_default(tmp_path, remote):
    with pytest.raises(GitLabIntegrationError):
        GitRunner().run(
            ["clone", remote.as_uri(), str(tmp_path / "c")],
            cwd=tmp_path,
            scratch_dir=tmp_path / "s",
        )


def test_hooks_in_untrusted_repo_do_not_run(tmp_path, remote):
    runner = GitRunner(allow_local_transport=True)
    dest = tmp_path / "clone"
    runner.run(["clone", remote.as_uri(), str(dest)], cwd=tmp_path, scratch_dir=tmp_path / "s")
    marker = tmp_path / "hook-ran"
    hook = dest / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch '{marker.as_posix()}'\n")
    os.chmod(hook, 0o755)
    (dest / "a.txt").write_text("x")
    runner.run(["add", "-A"], cwd=dest, scratch_dir=tmp_path / "s")
    runner.run(
        ["commit", "-m", "x"],
        cwd=dest,
        scratch_dir=tmp_path / "s",
        check=False,  # identity may be unset; irrelevant to the hook assertion
    )
    assert not marker.exists()
    git(dest, "status")  # sanity: repo is usable


# ----- end-to-end askpass against a local HTTP server -------------------------------------


class _AuthHandler(BaseHTTPRequestHandler):
    seen: list[str | None] = []

    def do_GET(self):  # noqa: N802
        _AuthHandler.seen.append(self.headers.get("Authorization"))
        if not self.headers.get("Authorization"):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="gitlab"')
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, *a):  # silence
        pass


@pytest.mark.skipif(shutil.which("sh") is None and sys.platform != "win32", reason="needs sh")
def test_askpass_end_to_end_sends_oauth2_basic_auth(tmp_path):
    _AuthHandler.seen = []
    server = HTTPServer(("127.0.0.1", 0), _AuthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/group/proj.git"
        with pytest.raises(GitLabIntegrationError):
            GitRunner(timeout_seconds=30).run(
                ["ls-remote", url],
                cwd=tmp_path,
                scratch_dir=tmp_path / "scratch",
                credential=SecretStr(READ_TOKEN),
            )
    finally:
        server.shutdown()
    auth = [h for h in _AuthHandler.seen if h]
    assert auth, f"git never presented credentials (saw {_AuthHandler.seen})"
    decoded = base64.b64decode(auth[0].split()[1]).decode()
    assert decoded == f"oauth2:{READ_TOKEN}"


# ----- update-ref: local-copy refs only ---------------------------------------------------

SHA = "a" * 40
REF = "refs/factory/0b7e4d52-9c1a-4a7e-8f3d-1c2b3a4d5e6f"


@pytest.mark.parametrize("name", ["base", "final", "iter-1", "iter-12"])
def test_update_ref_allows_the_local_copy_ref_shapes(name):
    runner = GitRunner()
    create = runner.build_command(["update-ref", f"{REF}/{name}", SHA])
    delete = runner.build_command(["update-ref", "-d", f"{REF}/{name}"])
    assert create[-3:] == ["update-ref", f"{REF}/{name}", SHA]
    assert delete[-3:] == ["update-ref", "-d", f"{REF}/{name}"]


def test_update_ref_accepts_a_sha256_object_name():
    GitRunner().build_command(["update-ref", f"{REF}/base", "b" * 64])


@pytest.mark.parametrize(
    "args",
    [
        ["update-ref", "refs/heads/main", SHA],
        ["update-ref", "refs/heads/ai-factory/US-001-x", SHA],
        ["update-ref", "refs/remotes/origin/main", SHA],
        ["update-ref", "refs/tags/v1", SHA],
        ["update-ref", "HEAD", SHA],
        ["update-ref", "refs/factory/x/other", SHA],
        ["update-ref", "refs/factory/x/iter-", SHA],
        ["update-ref", "refs/factory/x/iter-12345", SHA],
        ["update-ref", "refs/factory/../heads/main/base", SHA],
        ["update-ref", "refs/factory/x/y/base", SHA],
        ["update-ref", "refs/factory//base", SHA],
        ["update-ref", "-d", "refs/heads/main"],
        ["update-ref", "-d", "HEAD"],
        ["update-ref", "-d", "refs/remotes/origin/main"],
        ["update-ref", "-d"],
        ["update-ref", "-d", SHA],
        ["update-ref"],
        ["update-ref", f"{REF}/base"],
        ["update-ref", f"{REF}/base", "abc1234"],
        ["update-ref", f"{REF}/base", "main"],
        ["update-ref", f"{REF}/base", SHA, SHA],
        ["update-ref", "--stdin"],
        ["update-ref", "--no-deref", f"{REF}/base", SHA],
        ["update-ref", "--no-deref", "-d", f"{REF}/base"],
        ["update-ref", "-m", "msg", f"{REF}/base", SHA],
        ["update-ref", "-d", f"{REF}/base", SHA],
        ["update-ref", f"{REF}/base" + chr(10), SHA],
        ["update-ref", f"{REF}/base", SHA + chr(10)],
    ],
)
def test_update_ref_refuses_everything_else(args):
    with pytest.raises(GitLabIntegrationError) as exc_info:
        GitRunner().build_command(args)
    assert exc_info.value.category is FailureCategory.POLICY_VIOLATION


def test_branch_deletion_is_still_refused():
    for args in (["branch", "-d", "x"], ["branch", "-D", "x"], ["push", "origin", ":x"]):
        with pytest.raises(GitLabIntegrationError):
            GitRunner().build_command(args)


# ----- reset: only ``--hard <sha>`` -------------------------------------------------------


def test_reset_allows_exactly_hard_to_a_full_sha():
    assert GitRunner().build_command(["reset", "--hard", SHA])[-3:] == ["reset", "--hard", SHA]


@pytest.mark.parametrize(
    "args",
    [
        ["reset"],
        ["reset", "--hard"],
        ["reset", "--hard", "HEAD"],
        ["reset", "--hard", "HEAD~1"],
        ["reset", "--hard", "origin/main"],
        ["reset", "--hard", "main"],
        ["reset", "--hard", SHA[:7]],
        ["reset", "--hard", SHA, "--"],
        ["reset", "--soft", SHA],
        ["reset", "--mixed", SHA],
        ["reset", "--merge", SHA],
        ["reset", SHA],
        ["reset", "-q", "--hard", SHA],
        ["reset", "--hard", SHA + chr(10)],
    ],
)
def test_reset_refuses_everything_else(args):
    with pytest.raises(GitLabIntegrationError) as exc_info:
        GitRunner().build_command(args)
    assert exc_info.value.category is FailureCategory.POLICY_VIOLATION
