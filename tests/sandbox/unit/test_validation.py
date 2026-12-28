"""Spec validation, mounts, env/secrets, network and image rules."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import SecretStr

from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from gtaf_factory.sandbox.mounts import assert_mount_source_allowed, validate_workspace
from gtaf_factory.sandbox.network import resolve_network
from gtaf_factory.sandbox.policies import (
    NetworkMode,
    SandboxPolicy,
    factory_project_dir,
    validate_env,
    validate_image,
    validate_secret_env,
)
from tests.sandbox.unit.conftest import SECRET, make_spec

PROJECT = factory_project_dir()
POLICY_VIOLATION = SandboxFailureCategory.POLICY_VIOLATION
INVALID_INPUT = SandboxFailureCategory.INVALID_INPUT


def expect(category, fn, *a, **kw) -> SandboxError:
    with pytest.raises(SandboxError) as exc:
        fn(*a, **kw)
    assert exc.value.category is category, exc.value
    return exc.value


# ----- spec -------------------------------------------------------------------------------


def test_spec_rejects_bad_input(workspace):
    for override in [
        {"workflow_id": "../x"},
        {"workflow_id": ""},
        {"run_id": "a b"},
        {"run_id": "x" * 65},
        {"command": []},
        {"command": "echo hi"},  # a shell string is never accepted
        {"command": ["x"] * 65},
        {"command": ["a" * 8193]},
        {"command": ["echo", "a\x00b"]},
        {"command": [" "]},
        {"timeout_seconds": 0},
        {"cpus": -1},
        {"network_mode": "host"},
        {"docker_args": ["--privileged"]},  # extra="forbid"
    ]:
        expect(INVALID_INPUT, make_spec, workspace, **override)


def test_spec_errors_never_echo_secret_values(workspace):
    with pytest.raises(SandboxError) as exc:
        make_spec(workspace, secret_env={"OPENROUTER_API_KEY": 12345}, cpus="lots")
    assert "12345" not in str(exc.value) + str(exc.value.details)


def test_spec_is_frozen(workspace):
    spec = make_spec(workspace)
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        spec.command = ["rm", "-rf", "/"]  # type: ignore[misc]


def test_command_validator_failures_become_policy_violations(workspace):
    def deny(cmd):
        raise RuntimeError("curl is not allowed")

    spec = make_spec(workspace, command=["curl", "x"], command_validator=deny)
    err = expect(POLICY_VIOLATION, spec.run_command_validator)
    assert "curl is not allowed" in err.message
    make_spec(workspace, command_validator=lambda cmd: None).run_command_validator()


# ----- workspace / mounts ---------------------------------------------------------------


def test_valid_workspace(workspace, policy):
    assert validate_workspace(workspace, policy, PROJECT) == workspace.resolve()


def test_workspace_outside_root(tmp_path, policy):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    expect(POLICY_VIOLATION, validate_workspace, outside, policy, PROJECT)


def test_workspace_equal_to_root(root, policy):
    expect(POLICY_VIOLATION, validate_workspace, root, policy, PROJECT)


def test_workspace_nonexistent(root, policy):
    expect(POLICY_VIOLATION, validate_workspace, root / "nope", policy, PROJECT)


def test_workspace_is_a_file(root, policy):
    f = root / "file.txt"
    f.write_text("x")
    expect(POLICY_VIOLATION, validate_workspace, f, policy, PROJECT)


def test_workspace_dotdot(workspace, policy):
    expect(POLICY_VIOLATION, validate_workspace, workspace / ".." / "repo", policy, PROJECT)


@pytest.mark.parametrize("name", ["a,b", "a=b"])
def test_workspace_unsafe_characters(root, policy, name):
    bad = root / name
    bad.mkdir()
    expect(POLICY_VIOLATION, validate_workspace, bad, policy, PROJECT)


@pytest.mark.skipif(sys.platform == "win32", reason="not allowed in Windows file names")
@pytest.mark.parametrize("name", ["a" + chr(10) + "b", 'a"b'])
def test_workspace_newline_and_quote(root, policy, name):
    bad = root / name
    bad.mkdir()
    expect(POLICY_VIOLATION, validate_workspace, bad, policy, PROJECT)


def _symlink_or_junction(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
        return
    except OSError:
        pass
    if sys.platform == "win32":
        done = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True
        )
        if done.returncode == 0:
            return
    pytest.skip("cannot create symlinks or junctions here")


def test_workspace_symlink_rejected(root, policy, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    link = root / "wf-link"
    _symlink_or_junction(link, outside)
    expect(POLICY_VIOLATION, validate_workspace, link, policy, PROJECT)


def test_workspace_symlink_inside_root_still_rejected(root, policy, workspace):
    link = root / "alias"
    _symlink_or_junction(link, workspace)
    expect(POLICY_VIOLATION, validate_workspace, link, policy, PROJECT)


def test_deny_list_system_paths(policy):
    for source in [
        "/var/run/docker.sock",
        "/run/docker.sock",
        "/",
        "/etc",
        "/etc/passwd",
        "/home",
        "/root",
        "/var",
        "/proc",
        "/proc/1",
        "/sys",
        "/dev",
        "/usr",
        "/var/lib/docker/volumes",
    ]:
        expect(POLICY_VIOLATION, assert_mount_source_allowed, Path(source), policy, PROJECT)


def test_deny_list_project_dir_and_children(policy):
    expect(POLICY_VIOLATION, assert_mount_source_allowed, PROJECT, policy, PROJECT)
    expect(POLICY_VIOLATION, assert_mount_source_allowed, PROJECT / "sandbox", policy, PROJECT)
    expect(POLICY_VIOLATION, assert_mount_source_allowed, PROJECT.parent, policy, PROJECT)


def test_deny_list_home_root_and_parent(policy, root):
    for p in (Path.home(), root, root.parent):
        expect(POLICY_VIOLATION, assert_mount_source_allowed, p, policy, PROJECT)


def test_deny_list_env_files(policy, workspace):
    env = workspace / ".env"
    env.write_text("SECRET=1")
    expect(POLICY_VIOLATION, assert_mount_source_allowed, env, policy, PROJECT)
    expect(
        POLICY_VIOLATION,
        assert_mount_source_allowed,
        workspace / ".env.production",
        policy,
        PROJECT,
    )


def test_deny_list_extra_paths(root, workspace):
    policy = SandboxPolicy(workspace_root=root, extra_denied_mount_paths=(workspace,))
    expect(POLICY_VIOLATION, validate_workspace, workspace, policy, PROJECT)


def test_workspace_inside_project_dir_rejected():
    root = PROJECT / "tests"
    ws = root / "sandbox"
    policy = SandboxPolicy(workspace_root=root)
    expect(POLICY_VIOLATION, validate_workspace, ws, policy, PROJECT)


# ----- env / secrets ----------------------------------------------------------------------

ALWAYS_DENIED = [
    "GITLAB_WRITE_TOKEN",
    "GITHUB_TOKEN",
    "DATABASE_URL",
    "DB_HOST",
    "POSTGRES_PASSWORD",
    "PGPASSWORD",
    "AWS_ACCESS_KEY_ID",
    "GCP_CREDENTIALS",
    "AZURE_CLIENT_SECRET",
    "SSH_AUTH_SOCK",
    "DOCKER_HOST",
    "KUBECONFIG",
    "FACTORY_WORKSPACE_ROOT",
    "MY_PASSWORD",
    "A_PRIVATE_KEY_PATH",
]


def test_always_denied_names_in_env():
    for name in ALWAYS_DENIED:
        expect(POLICY_VIOLATION, validate_env, {name: "x"})


def test_always_denied_names_in_secret_env_even_if_allowlisted():
    for name in ALWAYS_DENIED:
        policy = SandboxPolicy(allowed_secret_env_names=frozenset({name}))
        expect(POLICY_VIOLATION, validate_secret_env, {name: SecretStr("x")}, policy)


def test_plain_env_rejects_secret_looking_names():
    for name in ["API_TOKEN", "MY_SECRET", "OPENROUTER_API_KEY", "KEYS"]:
        expect(POLICY_VIOLATION, validate_env, {name: "x"})


def test_a_secret_looking_name_may_carry_only_the_fixed_placeholder():
    from gtaf_factory.policy_engine.credentials import PLACEHOLDER_VALUE

    # A Django test run needs SECRET_KEY set to something; the placeholder cannot carry a secret.
    assert validate_env({"SECRET_KEY": PLACEHOLDER_VALUE}) == {"SECRET_KEY": PLACEHOLDER_VALUE}
    expect(POLICY_VIOLATION, validate_env, {"SECRET_KEY": PLACEHOLDER_VALUE + "x"})
    # Always-denied names stay refused, placeholder or not.
    for name in ALWAYS_DENIED:
        expect(POLICY_VIOLATION, validate_env, {name: PLACEHOLDER_VALUE})


def test_env_name_regex():
    for name in ["lower", "1ABC", "A-B", "A B", "", "É"]:
        expect(POLICY_VIOLATION, validate_env, {name: "x"})


def test_reserved_names_cannot_be_overridden():
    for name in ["HOME", "PATH", "HTTPS_PROXY", "NO_PROXY", "CI"]:
        expect(POLICY_VIOLATION, validate_env, {name: "x"})


@pytest.mark.parametrize("value", ["a" * 8193, "a\x00b"])
def test_env_value_limits(value):
    expect(POLICY_VIOLATION, validate_env, {"MY_FLAG": value})


def test_plain_env_ok():
    assert validate_env({"MY_FLAG": "1", "PYTHONHASHSEED": "0"}) == {
        "MY_FLAG": "1",
        "PYTHONHASHSEED": "0",
    }


def test_secret_env_requires_allowlist():
    secret = {"OPENROUTER_API_KEY": SecretStr(SECRET)}
    expect(POLICY_VIOLATION, validate_secret_env, secret, SandboxPolicy())
    allowed = SandboxPolicy(allowed_secret_env_names=frozenset({"OPENROUTER_API_KEY"}))
    assert validate_secret_env(secret, allowed) == secret


def test_secret_policy_error_does_not_echo_value():
    err = expect(
        POLICY_VIOLATION,
        validate_secret_env,
        {"OPENROUTER_API_KEY": SecretStr(SECRET)},
        SandboxPolicy(),
    )
    assert SECRET not in str(err) + str(err.details)


# ----- network ----------------------------------------------------------------------------


class _Net:
    def __init__(self, info):
        self.info = info
        self.asked: list[str] = []

    def inspect_network(self, name):
        self.asked.append(name)
        return self.info


def test_network_none():
    plan = resolve_network(NetworkMode.NONE, SandboxPolicy(), _Net(None))
    assert plan.docker_network == "none" and plan.env == {}


def test_bridge_requires_explicit_opt_in(caplog):
    expect(POLICY_VIOLATION, resolve_network, NetworkMode.BRIDGE, SandboxPolicy(), _Net(None))
    import logging

    with caplog.at_level(logging.WARNING):
        plan = resolve_network(
            NetworkMode.BRIDGE, SandboxPolicy(allow_bridge_network=True), _Net(None)
        )
    assert plan.docker_network == "bridge"
    assert any("BRIDGE" in r.message for r in caplog.records)


def test_proxy_requires_internal_network():
    expect(
        POLICY_VIOLATION,
        resolve_network,
        NetworkMode.PROXY,
        SandboxPolicy(),
        _Net({"Internal": False}),
    )
    expect(POLICY_VIOLATION, resolve_network, NetworkMode.PROXY, SandboxPolicy(), _Net(None))
    expect(POLICY_VIOLATION, resolve_network, NetworkMode.PROXY, SandboxPolicy(), _Net({}))


def test_proxy_mode_sets_proxy_env():
    net = _Net({"Internal": True})
    plan = resolve_network(NetworkMode.PROXY, SandboxPolicy(), net)
    assert net.asked == ["ai-factory-sandbox-net"]
    assert plan.docker_network == "ai-factory-sandbox-net"
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        assert plan.env[key] == "http://ai-factory-egress-proxy:8888"
    assert plan.env["NO_PROXY"] == "localhost,127.0.0.1"


def test_an_install_runner_with_the_npm_mirror_sends_npm_to_it_directly():
    """npm through the forward proxy opens a tunnel per download and runs out of memory; the
    install proxy's mirror is reached directly and every lock-file host is sent there."""
    policy = SandboxPolicy(npm_registry_url="http://ai-factory-preview-proxy:8889/")

    plan = resolve_network(NetworkMode.PROXY, policy, _Net({"Internal": True}))

    assert plan.env["NPM_CONFIG_REGISTRY"] == "http://ai-factory-preview-proxy:8889/"
    assert plan.env["NPM_CONFIG_REPLACE_REGISTRY_HOST"] == "always"
    assert plan.env["NO_PROXY"] == "localhost,127.0.0.1,ai-factory-preview-proxy"
    assert plan.env["HTTPS_PROXY"] == "http://ai-factory-egress-proxy:8888"  # pip etc. as before


def test_a_mirror_url_with_credentials_or_https_is_refused():
    for url in ("https://mirror:8889/", "http://user:pw@mirror:8889/", "ftp://mirror/"):
        expect(
            POLICY_VIOLATION,
            resolve_network,
            NetworkMode.PROXY,
            SandboxPolicy(npm_registry_url=url),
            _Net({"Internal": True}),
        )


def test_without_a_mirror_npm_is_not_told_about_one():
    plan = resolve_network(NetworkMode.PROXY, SandboxPolicy(), _Net({"Internal": True}))
    assert "NPM_CONFIG_REGISTRY" not in plan.env


def test_proxy_network_name_validated():
    for network in ["host", "bridge", "none", "bad name"]:
        expect(
            POLICY_VIOLATION,
            resolve_network,
            NetworkMode.PROXY,
            SandboxPolicy(proxy_network=network),
            _Net({"Internal": True}),
        )


@pytest.mark.parametrize("url", ["https://p:8888", "http://u:p@proxy:8888", "proxy:8888"])
def test_proxy_url_validated(url):
    expect(
        POLICY_VIOLATION,
        resolve_network,
        NetworkMode.PROXY,
        SandboxPolicy(proxy_url=url),
        _Net({"Internal": True}),
    )


# ----- image ------------------------------------------------------------------------------


def test_image_prefix_allowlist():
    for image in [
        "ubuntu:24.04",
        "python:3.12",
        "docker.io/ai-factory-sandbox:0.1.0",
        "",
        "-ai-factory-sandbox:x",
        "ai-factory-sandbox :1",
        "evil/ai-factory-sandbox:1",
    ]:
        expect(POLICY_VIOLATION, validate_image, image, SandboxPolicy())


def test_image_allowed():
    assert validate_image("ai-factory-sandbox:0.1.0", SandboxPolicy()) == "ai-factory-sandbox:0.1.0"


def test_host_env_is_irrelevant(monkeypatch):
    monkeypatch.setenv("GITLAB_WRITE_TOKEN", "canary-host")
    assert "GITLAB_WRITE_TOKEN" in os.environ
    assert validate_env({}) == {}


def test_proxy_mode_tells_java_tools_about_the_proxy():
    """Maven and Gradle do not read HTTP_PROXY: the JVM gets the proxy as system properties, or the
    install step fails with "unknown host" (the first Maven stack failed exactly so)."""
    plan = resolve_network(NetworkMode.PROXY, SandboxPolicy(), _Net({"Internal": True}))

    options = plan.env["JAVA_TOOL_OPTIONS"].split()
    assert "-Dhttps.proxyHost=ai-factory-egress-proxy" in options
    assert "-Dhttps.proxyPort=8888" in options
    assert "-Dhttp.proxyHost=ai-factory-egress-proxy" in options
    assert "-Dhttp.nonProxyHosts=localhost|127.0.0.1" in options


def test_no_java_options_without_the_proxy():
    assert (
        "JAVA_TOOL_OPTIONS"
        not in resolve_network(NetworkMode.NONE, SandboxPolicy(), _Net(None)).env
    )


def test_a_caller_cannot_set_the_java_options_the_sandbox_owns():
    expect(POLICY_VIOLATION, validate_env, {"JAVA_TOOL_OPTIONS": "-Dx=1"})
