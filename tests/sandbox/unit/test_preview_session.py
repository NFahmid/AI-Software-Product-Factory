"""Preview sessions: the mount carve-out, the gateway publish, detached runs and the reaper.

These are the security-relevant changes of the running-app feature, so every refusal has a test, and
every context other than ``preview_session`` is shown unchanged.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from gtaf_factory.sandbox.command_builder import (
    CONTAINER_NAME_PREFIX,
    assert_safe_create_args,
    build_create_args,
)
from gtaf_factory.sandbox.config import SandboxSettings
from gtaf_factory.sandbox.docker_cli import DockerCli
from gtaf_factory.sandbox.docker_runner import DockerRunner
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from gtaf_factory.sandbox.gateway import PUBLISH, assert_safe_gateway_args, build_gateway_args
from gtaf_factory.sandbox.models import SandboxSpec
from gtaf_factory.sandbox.mounts import assert_mount_source_allowed, validate_workspace
from gtaf_factory.sandbox.policies import NetworkMode, SandboxPolicy
from gtaf_factory.sandbox.reaper import reap_orphaned_containers, reap_preview_sessions
from tests.sandbox.unit.conftest import ENGINE, FakeCli, Scenario

GATEWAY_IMAGE = "ai-factory-preview-gateway:0.1.0"


def violation(fn, *args, **kwargs) -> SandboxError:
    with pytest.raises(SandboxError) as exc:
        fn(*args, **kwargs)
    assert exc.value.category is SandboxFailureCategory.POLICY_VIOLATION, exc.value
    return exc.value


@pytest.fixture
def factory(tmp_path: Path) -> Path:
    folder = tmp_path / "factory"
    folder.mkdir()
    return folder


@pytest.fixture
def copies(factory: Path) -> Path:
    root = factory / "local_copies"
    root.mkdir()
    return root


@pytest.fixture
def copy_repo(copies: Path) -> Path:
    repo = copies / "proj--main-0a1b2c3d" / "repo"
    repo.mkdir(parents=True)
    (repo.parent / ".private").mkdir()
    (repo / "package.json").write_text("{}")
    (repo / ".git").mkdir()
    return repo


@pytest.fixture
def ws_root(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    root.mkdir()
    return root


@pytest.fixture
def policy(copies: Path, ws_root: Path) -> SandboxPolicy:
    return SandboxPolicy(workspace_root=ws_root, local_copy_root=copies)


# ----- the mount carve-out (C1) -------------------------------------------------------------


def test_a_session_may_mount_a_local_copys_repo(policy, factory, copy_repo) -> None:
    resolved = validate_workspace(copy_repo, policy, factory, "preview_session")
    assert resolved == copy_repo.resolve()


@pytest.mark.parametrize("context", ["validation", "agent_shell", "harness"])
def test_no_other_context_may_mount_it(policy, factory, copy_repo, context) -> None:
    violation(validate_workspace, copy_repo, policy, factory, context)
    violation(assert_mount_source_allowed, copy_repo, policy, factory, context)


def test_the_default_context_is_unchanged(policy, factory, copy_repo) -> None:
    violation(validate_workspace, copy_repo, policy, factory)
    violation(assert_mount_source_allowed, copy_repo, policy, factory)


def test_sessions_are_off_without_a_local_copy_root(ws_root, factory, copy_repo) -> None:
    off = SandboxPolicy(workspace_root=ws_root)
    assert (
        "not enabled"
        in violation(validate_workspace, copy_repo, off, factory, "preview_session").message
    )


def test_only_the_repo_folder_of_a_copy_is_admitted(policy, factory, copies, copy_repo) -> None:
    copy = copy_repo.parent
    other = copy / "versions"
    other.mkdir()
    nested = copy_repo / "sub"
    nested.mkdir()
    outside = factory / "elsewhere" / "repo"
    outside.mkdir(parents=True)
    (outside.parent / ".private").mkdir()
    for bad in (copies, copy, other, nested, outside, factory):
        violation(validate_workspace, bad, policy, factory, "preview_session")


def test_a_folder_that_is_not_a_local_copy_is_refused(policy, factory, copies) -> None:
    plain = copies / "plain" / "repo"
    plain.mkdir(parents=True)  # no .private: nothing the factory made
    assert (
        "not a local copy"
        in violation(validate_workspace, plain, policy, factory, "preview_session").message
    )


def test_dot_dot_is_refused(policy, factory, copy_repo, copies) -> None:
    sneaky = copies / "proj--main-0a1b2c3d" / "repo" / ".." / "repo"
    violation(validate_workspace, sneaky, policy, factory, "preview_session")


def test_a_symlinked_copy_is_refused(policy, factory, copies, copy_repo, tmp_path) -> None:
    link = copies / "linked"
    try:
        os.symlink(copy_repo.parent, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks here")
    violation(validate_workspace, link / "repo", policy, factory, "preview_session")


def test_the_exemption_does_not_cover_the_rest_of_the_factory_folder(
    policy, factory, copy_repo
) -> None:
    for inside in (factory / "orchestrator", factory / "policies", factory):
        inside.mkdir(exist_ok=True)
        violation(assert_mount_source_allowed, inside, policy, factory, "preview_session")


def test_the_workspace_root_rules_still_hold_for_a_session(
    policy, factory, ws_root, copy_repo
) -> None:
    run = ws_root / "wf" / "run" / "repo"
    run.mkdir(parents=True)
    violation(validate_workspace, run, policy, factory, "preview_session")


def test_a_session_create_passes_the_builder_check_only_with_its_context(
    policy, factory, copy_repo
) -> None:
    runner_args = _app_args(policy, factory, copy_repo)
    assert_safe_create_args(runner_args, policy, factory, context="preview_session")
    violation(assert_safe_create_args, runner_args, policy, factory)
    violation(assert_safe_create_args, runner_args, policy, factory, context="validation")


def _app_args(policy, factory, repo) -> list[str]:
    from gtaf_factory.sandbox.command_builder import resolve_limits
    from gtaf_factory.sandbox.models import AppliedLimits  # noqa: F401
    from gtaf_factory.sandbox.mounts import build_mounts
    from gtaf_factory.sandbox.network import NetworkPlan

    spec = SandboxSpec(
        workflow_id="wf-1", run_id="session-1", workspace_path=repo, command=["npm", "run", "dev"]
    )
    limits = resolve_limits(spec, policy, timeout_ceiling=policy.preview_session_max_seconds)
    mounts = build_mounts(
        repo.resolve(), policy, git_read_only=True, uid=10001, gid=10001, project_dir=factory,
        context="preview_session",
    )  # fmt: skip
    plan = build_create_args(
        spec=spec, policy=policy, image="ai-factory-preview:0.2.0", limits=limits, mounts=mounts,
        network=NetworkPlan(NetworkMode.NONE, "ai-factory-preview-serve-net"),
        env={}, secret_env={},
        uid=10001, gid=10001, project_dir=factory, context="preview_session",
    )  # fmt: skip
    return plan.args


def test_the_app_container_never_publishes_a_port(policy, factory, copy_repo) -> None:
    args = _app_args(policy, factory, copy_repo)
    assert "--publish" not in args and "-p" not in args
    for flag in (["--publish", "127.0.0.1:0:8080"], ["-p", "8080:8080"], ["--publish-all"], ["-P"]):
        injected = [args[0], *flag, *args[1:]]
        violation(assert_safe_create_args, injected, policy, factory, context="preview_session")


def test_the_lifetime_ceiling_is_capped(policy) -> None:
    with pytest.raises(ValueError):
        SandboxPolicy(preview_session_max_seconds=28_801)
    assert SandboxPolicy().preview_session_max_seconds == 7200
    # the coding agent's ceiling is untouched
    assert policy.effective_timeout_ceiling == policy.timeout_seconds


# ----- the gateway (C2) ---------------------------------------------------------------------


def gateway_args(policy, **overrides) -> list[str]:
    values = {
        "policy": policy,
        "image": GATEWAY_IMAGE,
        "name": "ai-factory-wf-1-gw-1",
        "workflow_id": "wf-1",
        "run_id": "gw-1",
        "copy_id": "proj--main-0a1b2c3d",
        "target_host": "ai-factory-wf-1-session-1-abcd1234",
        "target_port": 3000,
        "networks": ["ai-factory-preview-gateway-egress", "ai-factory-preview-serve-net"],
    }
    values.update(overrides)
    return build_gateway_args(**values)


def test_the_gateway_publishes_exactly_one_loopback_port(policy) -> None:
    args = gateway_args(policy)
    assert args.count("--publish") == 1 and args[args.index("--publish") + 1] == PUBLISH
    assert PUBLISH == "127.0.0.1:0:8080"
    assert "--mount" not in args and "-v" not in args and "--volume" not in args
    for pair in (("--read-only",), ("--cap-drop", "ALL"), ("--security-opt", "no-new-privileges")):
        assert all(token in args for token in pair)
    assert args[-1] == GATEWAY_IMAGE


@pytest.mark.parametrize(
    "mutate",
    [
        lambda a: a + ["--mount", "type=bind,source=/,target=/x"],
        lambda a: [*a[:1], "--privileged", *a[1:]],
        lambda a: [*a[:1], "--cap-add", "NET_ADMIN", *a[1:]],
        lambda a: [*a[:1], "-v", "/:/host", *a[1:]],
        lambda a: [*a[:1], "--publish", "127.0.0.1:0:9999", *a[1:]],
        lambda a: [*a[:1], "-p", "8080:8080", *a[1:]],
        lambda a: [*a[:1], "-P", *a[1:]],
        lambda a: [*a[:1], "--network", "host", *a[1:]],
        lambda a: [*a[:1], "--network", "bridge", *a[1:]],
        lambda a: [*a[:1], "--userns", "host", *a[1:]],
        lambda a: [*a[:1], "--pid", "host", *a[1:]],
        lambda a: [*a[:1], "-e", "TARGET_HOST=evil", *a[1:]],
        lambda a: [*a[:1], "-e", "SECRET=x", *a[1:]],
        lambda a: a + ["sh", "-c", "id"],
        lambda a: [t for t in a if t != "--read-only"],
        lambda a: [t.replace("ALL", "NET_RAW") for t in a],
        lambda a: [
            t.replace("ai-factory-preview-gateway:0.1.0", "ai-factory-preview:0.2.0") for t in a
        ],
        lambda a: [t.replace("127.0.0.1:0:8080", "0.0.0.0:0:8080") for t in a],
        lambda a: [t.replace("127.0.0.1:0:8080", "8080") for t in a],
        lambda a: [t.replace("10002:10002", "0:0") for t in a],
    ],
)
def test_a_gateway_create_that_widens_the_container_is_refused(policy, mutate) -> None:
    violation(assert_safe_gateway_args, mutate(gateway_args(policy)))


def test_the_gateway_forwards_only_to_a_factory_container(policy) -> None:
    for host in ("example.com", "10.0.0.5", "localhost", "ai-factory"):
        violation(gateway_args, policy, target_host=host)
    violation(gateway_args, policy, target_port=0)
    violation(gateway_args, policy, target_port=70000)
    violation(gateway_args, policy, networks=["host"])
    violation(gateway_args, policy, networks=["a", "b", "c", "d"])
    violation(gateway_args, policy, image="alpine:3")


class _RecordingCli(DockerCli):
    """The real validation, and a stub instead of the docker process."""

    def __init__(self) -> None:
        super().__init__()
        self.executed: list[list[str]] = []

    def _execute(self, args):  # pragma: no cover - not used
        raise AssertionError


def test_only_the_gateway_create_may_carry_publish(policy, monkeypatch) -> None:
    cli = DockerCli()
    sent: list[list[str]] = []

    class Done:
        returncode = 0
        stdout = "abc\n"
        stderr = ""

    monkeypatch.setattr(
        "gtaf_factory.sandbox.docker_cli.subprocess.run",
        lambda argv, **kw: sent.append(argv) or Done(),
    )
    gateway = gateway_args(policy)
    # the generic entry point refuses it, whatever the caller is
    violation(cli.run, gateway)
    assert sent == []
    cli.create_gateway(gateway)
    assert len(sent) == 1 and "--publish" in sent[0]
    # and the gateway entry point refuses anything that is not the gateway shape
    sandbox_create = ["create", "--name", "x", "--publish", PUBLISH, "ai-factory-sandbox:0.2.0"]
    violation(cli.create_gateway, sandbox_create)
    violation(cli.create_gateway, ["start", "x"])
    assert len(sent) == 1


def test_stop_is_allowed_and_network_connect_is_not(monkeypatch) -> None:
    cli = DockerCli()
    sent: list[list[str]] = []

    class Done:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(
        "gtaf_factory.sandbox.docker_cli.subprocess.run",
        lambda argv, **kw: sent.append(argv) or Done(),
    )
    cli.stop("ai-factory-x")
    assert sent[0][1:3] == ["stop", "--time"] and sent[0][-1] == "ai-factory-x"
    for args in (
        ["network", "connect", "bridge", "x"],
        ["network", "create", "x"],
        ["exec", "x"],
        ["cp", "a", "b"],
    ):
        violation(cli.run, args)


# ----- detached runs ------------------------------------------------------------------------


def session_runner(policy, copies, factory, sink=None, scenario=None, clock=None):
    from tests.sandbox.unit.conftest import FakeClock

    settings = SandboxSettings(  # type: ignore[call-arg]
        _env_file=None,
        factory_workspace_root=str(policy.workspace_root),
        local_preview_app_enabled=True,
        local_copy_root_path=str(copies),
    )
    cli = FakeCli(scenario or Scenario(), clock or FakeClock())
    runner = DockerRunner(ENGINE, audit_sink=sink, cli=cli, settings=settings, project_dir=factory)
    return runner, cli


def session_spec(repo, **overrides) -> SandboxSpec:
    values = {
        "workflow_id": "wf-1",
        "run_id": "session-1",
        "workspace_path": repo,
        "command": ["npm", "run", "dev"],
        "env": {"PORT": "3000"},
    }
    values.update(overrides)
    return SandboxSpec(**values)


def test_start_detached_creates_and_starts_without_waiting(
    policy, copies, factory, copy_repo, sink
) -> None:
    runner, cli = session_runner(policy, copies, factory, sink)
    handle = runner.start_detached(session_spec(copy_repo, memory="4g"))
    assert cli.ops() == ["image inspect", "network inspect", "create", "start"]
    create = next(args for op, args in cli.calls if op == "create")
    assert "--publish" not in create and "-p" not in create
    assert (
        "--network" in create
        and create[create.index("--network") + 1] == "ai-factory-preview-serve-net"
    )
    assert "ai-factory.kind=preview-session" in create
    assert "ai-factory.copy_id=proj--main-0a1b2c3d" in create
    mount = create[create.index("--mount") + 1]
    assert str(copy_repo.resolve()) in mount
    assert any("target=/workspace/.git,readonly" in token for token in create)
    assert handle.name.startswith(CONTAINER_NAME_PREFIX) and handle.max_seconds == 7200
    assert (
        handle.network == "ai-factory-preview-serve-net" and handle.copy_id == "proj--main-0a1b2c3d"
    )
    assert sink.types() == ["sandbox.session_started"]


def test_a_session_gets_no_secrets_and_no_proxy_by_default(
    policy, copies, factory, copy_repo
) -> None:
    runner, cli = session_runner(policy, copies, factory)
    runner.start_detached(session_spec(copy_repo))
    create = next(args for op, args in cli.calls if op == "create")
    env = [create[i + 1] for i, t in enumerate(create) if t == "-e"]
    assert not any(e.lower().startswith(("http_proxy", "https_proxy")) for e in env)
    assert not any(k in e for e in env for k in ("KEY", "TOKEN", "SECRET", "PASSWORD"))


def test_a_session_command_follows_the_preview_session_policy(
    policy, copies, factory, copy_repo
) -> None:
    runner, cli = session_runner(policy, copies, factory)
    for command in (
        ["python3", "-m", "http.server"],
        ["bash", "-c", "npm run dev"],
        ["opencode", "run"],
    ):
        violation(runner.start_detached, session_spec(copy_repo, command=command))
    assert "create" not in cli.ops()


def test_a_session_is_refused_a_bridge_network_and_a_longer_life(
    policy, copies, factory, copy_repo
) -> None:
    runner, cli = session_runner(policy, copies, factory)
    violation(runner.start_detached, session_spec(copy_repo, network_mode=NetworkMode.BRIDGE))
    violation(runner.start_detached, session_spec(copy_repo, timeout_seconds=7201))
    assert "create" not in cli.ops()


def test_a_session_needs_the_internal_serve_network(policy, copies, factory, copy_repo) -> None:
    runner, cli = session_runner(
        policy, copies, factory, scenario=Scenario(network={"Internal": False})
    )
    violation(runner.start_detached, session_spec(copy_repo))
    runner, cli = session_runner(policy, copies, factory, scenario=Scenario(network=None))
    violation(runner.start_detached, session_spec(copy_repo))


def test_run_in_the_session_context_runs_to_completion_for_an_install(
    policy, copies, factory, copy_repo
) -> None:
    """The install step of a running app: same mount rules, but waited for and removed."""
    runner, cli = session_runner(policy, copies, factory)
    spec = session_spec(copy_repo, command=["npm", "ci"], timeout_seconds=60, memory="2g")
    result = runner.run(spec, context="preview_session")
    assert result.container_removed and result.exit_code == 0
    assert cli.ops()[:3] == ["image inspect", "network inspect", "create"]
    assert cli.ops()[-2:] == ["rm", "inspect"]


def test_the_run_context_on_the_same_path_is_still_refused(
    policy, copies, factory, copy_repo
) -> None:
    runner, cli = session_runner(policy, copies, factory)
    violation(runner.run, session_spec(copy_repo), context="validation")
    assert "create" not in cli.ops()


def test_the_gateway_is_started_and_its_port_read_back(
    policy, copies, factory, copy_repo, sink
) -> None:
    runner, cli = session_runner(policy, copies, factory, sink)
    app = runner.start_detached(session_spec(copy_repo))
    gateway = runner.start_gateway(app, target_port=3000)
    assert gateway.host_port == 49321
    create = next(args for op, args in cli.calls if op == "create_gateway")
    assert create.count("--publish") == 1 and "TARGET_HOST=" + app.name in create
    networks = [create[i + 1] for i, t in enumerate(create) if t == "--network"]
    assert networks == ["ai-factory-preview-gateway-egress", "ai-factory-preview-serve-net"]
    assert "sandbox.gateway_started" in sink.types()


def test_a_gateway_port_that_is_not_loopback_removes_the_gateway(
    policy, copies, factory, copy_repo
) -> None:
    open_port = {"8080/tcp": [{"HostIp": "0.0.0.0", "HostPort": "49321"}]}
    runner, cli = session_runner(policy, copies, factory, scenario=Scenario(published=open_port))
    app = runner.start_detached(session_spec(copy_repo))
    err = violation(runner.start_gateway, app, target_port=3000)
    assert "127.0.0.1" in err.message
    assert "rm" in cli.ops()


def test_a_missing_or_unlabelled_gateway_image_is_refused(
    policy, copies, factory, copy_repo
) -> None:
    runner, cli = session_runner(
        policy, copies, factory, scenario=Scenario(gateway_image_labelled=False)
    )
    app = runner.start_detached(session_spec(copy_repo))
    with pytest.raises(SandboxError) as exc:
        runner.start_gateway(app, target_port=3000)
    assert exc.value.category is SandboxFailureCategory.IMAGE_NOT_FOUND
    assert "create_gateway" not in cli.ops()


def test_the_gateway_needs_an_ordinary_egress_network(policy, copies, factory, copy_repo) -> None:
    runner, cli = session_runner(
        policy, copies, factory, scenario=Scenario(egress_network={"Internal": True})
    )
    app = runner.start_detached(session_spec(copy_repo))
    violation(runner.start_gateway, app, target_port=3000)
    assert "create_gateway" not in cli.ops()


def test_stop_container_stops_removes_and_verifies(
    policy, copies, factory, copy_repo, sink
) -> None:
    runner, cli = session_runner(policy, copies, factory, sink)
    app = runner.start_detached(session_spec(copy_repo))
    assert runner.stop_container(app.workflow_id, app.name) is True
    assert cli.ops()[-3:] == ["stop", "rm", "inspect"]
    assert "sandbox.container_removed" in sink.types()


def test_stop_container_reports_a_container_it_could_not_remove(
    policy, copies, factory, copy_repo
) -> None:
    runner, cli = session_runner(policy, copies, factory, scenario=Scenario(survives_remove=True))
    app = runner.start_detached(session_spec(copy_repo))
    assert runner.stop_container(app.workflow_id, app.name) is False


# ----- the reaper ---------------------------------------------------------------------------


class ReapCli:
    def __init__(self, rows: dict[str, list[dict[str, str]]]) -> None:
        self.rows = rows
        self.removed: list[str] = []

    def list_labelled(self, label: str) -> list[dict[str, str]]:
        return self.rows.get(label, [])

    def remove(self, name: str) -> None:
        self.removed.append(name)


def row(name: str, kind: str, copy: str, created: int = 0) -> dict[str, str]:
    labels = (
        f"ai-factory.sandbox=true,ai-factory.kind={kind},ai-factory.copy_id={copy},"
        f"ai-factory.created_at={created}"
    )
    return {"Names": name, "Labels": labels}


def test_the_reaper_removes_only_sessions_whose_copy_is_free() -> None:
    cli = ReapCli(
        {
            "ai-factory.kind=preview-session": [
                row("ai-factory-a-app", "preview-session", "copy-a"),
                row("ai-factory-b-app", "preview-session", "copy-b"),
            ],
            "ai-factory.kind=preview-gateway": [
                row("ai-factory-a-gw", "preview-gateway", "copy-a"),
                row("ai-factory-b-gw", "preview-gateway", "copy-b"),
            ],
        }
    )
    removed = reap_preview_sessions(cli, lambda copy: copy == "copy-a")
    assert removed == ["ai-factory-a-gw", "ai-factory-a-app"]  # gateway first; copy-b is in use
    assert cli.removed == removed


def test_the_reaper_can_be_limited_to_one_copy_and_ignores_unlabelled_rows() -> None:
    cli = ReapCli(
        {
            "ai-factory.kind=preview-session": [
                row("ai-factory-a-app", "preview-session", "copy-a"),
                row("ai-factory-b-app", "preview-session", "copy-b"),
                {"Names": "other", "Labels": "ai-factory.kind=preview-session"},
                {
                    "Names": "ai-factory-c",
                    "Labels": "ai-factory.kind=preview-session,ai-factory.copy_id=copy-a",
                },
            ],
        }
    )
    assert reap_preview_sessions(cli, lambda copy: True, only_copy="copy-a") == ["ai-factory-a-app"]


def test_the_run_reaper_leaves_preview_sessions_alone() -> None:
    cli = ReapCli(
        {
            "ai-factory.sandbox=true": [
                row("ai-factory-old-run", "x", "copy-a", created=1),
                row("ai-factory-app", "preview-session", "copy-a", created=1),
                row("ai-factory-gw", "preview-gateway", "copy-a", created=1),
            ]
        }
    )
    assert reap_orphaned_containers(cli, 10, now=100_000) == ["ai-factory-old-run"]


def test_the_reaper_reports_each_copy_it_cleaned_once() -> None:
    cli = ReapCli(
        {
            "ai-factory.kind=preview-session": [
                row("ai-factory-a-app", "preview-session", "copy-a")
            ],
            "ai-factory.kind=preview-gateway": [
                row("ai-factory-a-gw", "preview-gateway", "copy-a")
            ],
        }
    )
    seen: list[str] = []
    reap_preview_sessions(cli, lambda copy: True, on_reaped=seen.append)
    assert seen == ["copy-a"]

    def boom(copy: str) -> None:
        raise RuntimeError("never propagates")

    cli2 = ReapCli(
        {"ai-factory.kind=preview-session": [row("ai-factory-b-app", "preview-session", "copy-b")]}
    )
    assert reap_preview_sessions(cli2, lambda copy: True, on_reaped=boom) == ["ai-factory-b-app"]
