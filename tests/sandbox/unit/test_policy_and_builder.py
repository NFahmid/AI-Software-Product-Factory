"""Policy defaults, limit tightening, the create-argument builder and its safety check."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import SecretStr

from gtaf_factory.sandbox.command_builder import (
    BASE_ENV,
    FORBIDDEN_FLAGS,
    assert_safe_create_args,
    build_create_args,
    resolve_limits,
)
from gtaf_factory.sandbox.config import SandboxSettings, build_sandbox_policy
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from gtaf_factory.sandbox.mounts import build_mounts
from gtaf_factory.sandbox.network import NetworkPlan
from gtaf_factory.sandbox.policies import (
    NetworkMode,
    SandboxPolicy,
    factory_project_dir,
    parse_size,
)
from tests.sandbox.unit.conftest import SECRET, make_spec

PROJECT = factory_project_dir()


def expect(category: SandboxFailureCategory, fn, *a, **kw) -> SandboxError:
    with pytest.raises(SandboxError) as exc:
        fn(*a, **kw)
    assert exc.value.category is category, exc.value
    return exc.value


# ----- defaults ---------------------------------------------------------------------------


def test_policy_defaults_are_most_restrictive():
    p = SandboxPolicy()
    assert p.network_mode is NetworkMode.NONE
    assert p.allow_bridge_network is False
    assert p.git_read_only is True
    assert p.tmpfs_noexec is True
    assert p.allowed_secret_env_names == frozenset()
    # The registry's images: the three shipped ones, plus any a person approved for another stack
    # (sandbox/bundles/<id>, which a developer's own checkout may hold).
    assert p.image_allowed_prefixes[0] == "ai-factory-sandbox:"
    assert {"ai-factory-flutter:", "ai-factory-node-npm:"} <= set(p.image_allowed_prefixes)
    assert (p.memory, p.cpus, p.pids_limit, p.timeout_seconds) == ("2g", 2.0, 256, 600)


def test_settings_defaults_match_policy_defaults(engine):
    # With no SANDBOX_* overrides, the effective sandbox policy is the policy file's.
    policy = build_sandbox_policy(engine, SandboxSettings(_env_file=None))  # type: ignore[call-arg]
    defaults = SandboxPolicy()
    for name in (
        "network_mode",
        "allow_bridge_network",
        "git_read_only",
        "memory",
        "cpus",
        "pids_limit",
        "timeout_seconds",
        "max_output_bytes",
        "max_workspace_bytes",
        "image",
        "image_allowed_prefixes",
    ):
        assert getattr(policy, name) == getattr(defaults, name), name
    # The secret allowlist now comes from security_policy.yaml (sandbox_container).
    assert policy.allowed_secret_env_names == {"OPENROUTER_API_KEY"}
    assert policy.timeout_ceiling_seconds == 1800 and policy.agent_timeout_seconds == 1800


def test_settings_parse_env_and_can_only_tighten(monkeypatch, engine):
    monkeypatch.setenv("SANDBOX_NETWORK_MODE", "proxy")  # looser than the policy's "none"
    monkeypatch.setenv("SANDBOX_ALLOWED_SECRET_ENV_NAMES", "OPENROUTER_API_KEY, X_KEY")
    monkeypatch.setenv("SANDBOX_IMAGE_ALLOWED_PREFIXES", "ai-factory-sandbox:,other:")
    monkeypatch.setenv("SANDBOX_MEMORY", "8g")  # looser: ignored
    monkeypatch.setenv("SANDBOX_PIDS_LIMIT", "64")  # tighter: applied
    policy = build_sandbox_policy(engine, SandboxSettings(_env_file=None))  # type: ignore[call-arg]
    assert policy.network_mode is NetworkMode.NONE
    assert policy.allowed_secret_env_names == {"OPENROUTER_API_KEY"}  # intersection
    assert policy.image_allowed_prefixes == ("ai-factory-sandbox:", "other:")
    assert policy.memory == "2g" and policy.pids_limit == 64


def test_secret_names_can_be_tightened_to_none(monkeypatch, engine):
    monkeypatch.setenv("SANDBOX_ALLOWED_SECRET_ENV_NAMES", "NONE")
    policy = build_sandbox_policy(engine, SandboxSettings(_env_file=None))  # type: ignore[call-arg]
    assert policy.allowed_secret_env_names == frozenset()


def test_legacy_restricted_network_mode_fails_closed(monkeypatch):
    monkeypatch.setenv("SANDBOX_NETWORK_MODE", "restricted")
    with pytest.raises(ValueError):
        SandboxSettings(_env_file=None)  # type: ignore[call-arg]


@pytest.mark.parametrize("uid", [0, -1])
def test_policy_rejects_root_uid(uid):
    with pytest.raises(ValueError):
        SandboxPolicy(run_uid=uid)


def test_parse_size():
    for value, expected in [
        ("512m", 512 * 1024**2),
        ("2g", 2 * 1024**3),
        ("1048576", 1048576),
        ("64K", 65536),
    ]:
        assert parse_size(value) == expected


def test_parse_size_rejects():
    for value in ["", "abc", "-1m", "0", "1t", "1.5g"]:
        with pytest.raises(ValueError):
            parse_size(value)


# ----- limits ------------------------------------------------------------------------------


def test_limits_default_to_policy(workspace, policy):
    limits = resolve_limits(make_spec(workspace), policy)
    assert (limits.timeout_seconds, limits.memory_bytes, limits.cpus) == (600, 2 * 1024**3, 2.0)


def test_limits_can_be_tightened(workspace, policy):
    limits = resolve_limits(make_spec(workspace, timeout_seconds=5, memory="64m", cpus=0.5), policy)
    assert (limits.timeout_seconds, limits.memory_bytes, limits.cpus) == (5, 64 * 1024**2, 0.5)


def test_limits_cannot_be_loosened(workspace, policy):
    for override in [
        {"timeout_seconds": 601},
        {"memory": "3g"},
        {"cpus": 2.5},
        {"memory": "1m"},
        {"memory": "lots"},
    ]:
        expect(
            SandboxFailureCategory.POLICY_VIOLATION,
            resolve_limits,
            make_spec(workspace, **override),
            policy,
        )


# ----- builder -----------------------------------------------------------------------------


def build(
    workspace: Path,
    policy: SandboxPolicy,
    *,
    git_read_only=True,
    network=None,
    env=None,
    secret_env=None,
    **spec_kw,
):
    spec = make_spec(workspace, **spec_kw)
    mounts = build_mounts(
        workspace.resolve(),
        policy,
        git_read_only=git_read_only,
        uid=10001,
        gid=10001,
        project_dir=PROJECT,
    )
    return build_create_args(
        spec=spec,
        policy=policy,
        image="ai-factory-sandbox:0.1.0",
        limits=resolve_limits(spec, policy),
        mounts=mounts,
        network=network or NetworkPlan(mode=NetworkMode.NONE, docker_network="none"),
        env=env or {},
        secret_env=secret_env or {},
        uid=10001,
        gid=10001,
        project_dir=PROJECT,
        name="ai-factory-wf-1-run-1-deadbeef",
        now=1700000000,
        owner_pid=4242,
    )


def pairs(args: list[str]) -> list[tuple[str, str]]:
    return [(args[i], args[i + 1]) for i in range(len(args) - 1)]


def test_builder_emits_every_hardening_flag(workspace, policy):
    args = build(workspace, policy).args
    p = pairs(args)
    expected_pairs = [
        ("--name", "ai-factory-wf-1-run-1-deadbeef"),
        ("--label", "ai-factory.sandbox=true"),
        ("--label", "ai-factory.workflow_id=wf-1"),
        ("--label", "ai-factory.run_id=run-1"),
        ("--label", "ai-factory.created_at=1700000000"),
        ("--label", "ai-factory.owner_pid=4242"),
        ("--pull", "never"),
        ("--cap-drop", "ALL"),
        ("--security-opt", "no-new-privileges"),
        ("--user", "10001:10001"),
        ("--pids-limit", "256"),
        ("--memory", str(2 * 1024**3)),
        ("--memory-swap", str(2 * 1024**3)),
        ("--cpus", "2"),
        ("--ulimit", "nofile=1024:1024"),
        ("--ulimit", "core=0"),
        ("--ulimit", f"fsize={512 * 1024**2}:{512 * 1024**2}"),
        ("--ipc", "private"),
        ("--hostname", "sandbox"),
        ("--workdir", "/workspace"),
        ("--log-driver", "json-file"),
        ("--log-opt", "max-size=10m"),
        ("--log-opt", "max-file=1"),
        ("--network", "none"),
    ]
    for pair in expected_pairs:
        assert pair in p, pair
    for flag in ("--init", "--read-only", "--no-healthcheck"):
        assert flag in args
    assert args[0] == "create" and args[-3:] == ["sh", "-c", "echo hi"]
    assert args[-4] == "ai-factory-sandbox:0.1.0"


def test_builder_never_emits_forbidden_flags(workspace, policy):
    args = build(workspace, policy).args
    flag_region = args[: args.index("ai-factory-sandbox:0.1.0")]
    assert not set(flag_region) & FORBIDDEN_FLAGS
    assert "--rm" not in flag_region and "seccomp=unconfined" not in args


def test_exact_mount_arguments(workspace, policy):
    ws = workspace.resolve()
    args = build(workspace, policy).args
    mounts = [v for f, v in pairs(args) if f == "--mount"]
    assert mounts == [
        f"type=bind,source={ws},target=/workspace,bind-propagation=rprivate",
        f"type=bind,source={ws / '.git'},target=/workspace/.git,readonly,bind-propagation=rprivate",
    ]
    tmpfs = [v for f, v in pairs(args) if f == "--tmpfs"]
    assert (
        tmpfs[0].startswith("/tmp:rw,nosuid,nodev,noexec,size=")
        and "uid=10001,gid=10001" in tmpfs[0]
    )
    assert tmpfs[1].startswith("/home/sandbox:rw,nosuid,nodev,size=") and "mode=0700" in tmpfs[1]
    assert "noexec" not in tmpfs[1]


def test_no_nested_git_mount_when_relaxed_or_absent(workspace, policy, root):
    args = build(workspace, policy, git_read_only=False).args
    assert sum(1 for a in args if a.startswith("type=bind")) == 1
    bare = root / "wf-1" / "run-2"
    bare.mkdir()
    args = build(bare, policy).args
    assert sum(1 for a in args if a.startswith("type=bind")) == 1


def test_tmpfs_exec_allowed_when_policy_says_so(workspace, root):
    policy = SandboxPolicy(workspace_root=root, tmpfs_noexec=False)
    tmpfs = [v for f, v in pairs(build(workspace, policy).args) if f == "--tmpfs"]
    assert "noexec" not in tmpfs[0]


def test_environment_is_minimal_and_secrets_are_names_only(workspace, policy):
    plan = build(
        workspace,
        policy,
        env={"MY_FLAG": "1"},
        secret_env={"OPENROUTER_API_KEY": SecretStr(SECRET)},
    )
    envs = [v for f, v in pairs(plan.args) if f == "-e"]
    assert envs == [*(f"{k}={v}" for k, v in BASE_ENV.items()), "MY_FLAG=1", "OPENROUTER_API_KEY"]
    assert all(SECRET not in a for a in plan.args)
    assert plan.secret_values["OPENROUTER_API_KEY"].get_secret_value() == SECRET


def test_proxy_env_added(workspace, policy):
    net = NetworkPlan(
        mode=NetworkMode.PROXY,
        docker_network="ai-factory-sandbox-net",
        env={"HTTPS_PROXY": "http://p:8888", "https_proxy": "http://p:8888"},
    )
    args = build(workspace, policy, network=net).args
    assert ("--network", "ai-factory-sandbox-net") in pairs(args)
    assert "HTTPS_PROXY=http://p:8888" in args and "https_proxy=http://p:8888" in args


def test_container_command_may_contain_flag_like_strings(workspace, policy):
    # Arguments after the image belong to the container, not docker.
    plan = build(workspace, policy, command=["echo", "--privileged", "-v", "/:/host"])
    assert plan.args[-3:] == ["--privileged", "-v", "/:/host"]


# ----- assert_safe_create_args -----------------------------------------------------------


def _with(args: list[str], *extra: str) -> list[str]:
    i = args.index("ai-factory-sandbox:0.1.0")
    return args[:i] + list(extra) + args[i:]


def _replace(args: list[str], flag: str, value: str) -> list[str]:
    out = list(args)
    out[out.index(flag) + 1] = value
    return out


def test_assert_safe_rejects_each_forbidden_addition(workspace, policy):
    for extra in [
        ("--privileged",),
        ("--cap-add", "SYS_ADMIN"),
        ("--cap-add=NET_ADMIN",),
        ("--device", "/dev/kvm"),
        ("--pid", "host"),
        ("--uts", "host"),
        ("--userns", "host"),
        ("--volumes-from", "other"),
        ("-v", "/:/host"),
        ("--volume", "/var/run/docker.sock:/var/run/docker.sock"),
        ("--oom-kill-disable",),
        ("--group-add", "docker"),
        ("--security-opt", "seccomp=unconfined"),
        ("--security-opt", "apparmor=unconfined"),
        ("--sysctl", "net.ipv4.ip_forward=1"),
        ("--env-file", ".env"),
        ("--rm",),
        ("--net", "host"),
        ("--runtime", "runc"),
        ("--entrypoint", "sh"),
        ("-p", "80:80"),
        ("--something-new", "x"),
        ("-it",),
        ("--mount", "type=bind,source=/var/run/docker.sock,target=/x,bind-propagation=rprivate"),
        ("--mount", "type=volume,source=data,target=/data"),
    ]:
        args = _with(build(workspace, policy).args, *extra)
        expect(
            SandboxFailureCategory.POLICY_VIOLATION, assert_safe_create_args, args, policy, PROJECT
        )


def test_assert_safe_rejects_unsafe_values(workspace, policy):
    for flag, value in [
        ("--network", "host"),
        ("--network", "container:abc"),
        ("--ipc", "host"),
        ("--user", "0:0"),
        ("--user", "root"),
        ("--user", "10001:0"),
        ("--user", "0"),
        ("--pull", "always"),
        ("--memory-swap", "-1"),
        ("--security-opt", "no-new-privileges:false"),
    ]:
        args = _replace(build(workspace, policy).args, flag, value)
        expect(
            SandboxFailureCategory.POLICY_VIOLATION, assert_safe_create_args, args, policy, PROJECT
        )


@pytest.mark.parametrize("flag", ["--read-only", "--init", "--no-healthcheck"])
def test_assert_safe_requires_hardening_flags(workspace, policy, flag):
    args = [a for a in build(workspace, policy).args if a != flag]
    expect(SandboxFailureCategory.POLICY_VIOLATION, assert_safe_create_args, args, policy, PROJECT)


def test_assert_safe_requires_cap_drop_all(workspace, policy):
    args = build(workspace, policy).args
    i = args.index("--cap-drop")
    del args[i : i + 2]
    expect(SandboxFailureCategory.POLICY_VIOLATION, assert_safe_create_args, args, policy, PROJECT)


def test_assert_safe_rejects_second_network(workspace, policy):
    args = _with(build(workspace, policy).args, "--network", "bridge")
    expect(SandboxFailureCategory.POLICY_VIOLATION, assert_safe_create_args, args, policy, PROJECT)


def test_assert_safe_rejects_extra_workspace_mount(workspace, policy, root):
    other = root / "wf-1" / "other"
    other.mkdir()
    args = _with(
        build(workspace, policy).args,
        "--mount",
        f"type=bind,source={other},target=/workspace,bind-propagation=rprivate",
    )
    expect(SandboxFailureCategory.POLICY_VIOLATION, assert_safe_create_args, args, policy, PROJECT)


def test_assert_safe_accepts_builder_output(workspace, policy):
    assert_safe_create_args(build(workspace, policy).args, policy, PROJECT)


# ----- dependency volumes (sandbox/deps.py) ------------------------------------------------

DEPS = "ai-factory-deps-" + "c" * 16 + "-frontend-node-modules"


def test_assert_safe_accepts_a_dependency_volume_inside_the_workspace(workspace, policy):
    args = _with(
        build(workspace, policy).args,
        "--mount",
        f"type=volume,source={DEPS},target=/workspace/frontend/node_modules",
    )
    assert_safe_create_args(args, policy, PROJECT)


@pytest.mark.parametrize(
    "mount",
    [
        f"type=volume,source={DEPS},target=/etc",
        f"type=volume,source={DEPS},target=/workspace/../etc",
        f"type=volume,source={DEPS},target=/workspace/.git/hooks",
        f"type=volume,source={DEPS},target=/workspace",
        f"type=volume,source={DEPS},target=/workspace/x,volume-driver=local",
        "type=volume,source=ai-factory-deps-nothex-x,target=/workspace/x",
    ],
)
def test_assert_safe_refuses_a_dependency_volume_anywhere_else(workspace, policy, mount):
    args = _with(build(workspace, policy).args, "--mount", mount)
    expect(SandboxFailureCategory.POLICY_VIOLATION, assert_safe_create_args, args, policy, PROJECT)
