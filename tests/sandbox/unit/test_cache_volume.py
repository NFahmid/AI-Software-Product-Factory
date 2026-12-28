"""The package cache on a named Docker volume.

An image that keeps a package cache says so in a label; the runner then mounts that volume
(read-only for everything except an install container) and points the tool at it. The safety check
allows exactly one such volume of a fixed shape and nothing else that is not a bind mount.
"""

from __future__ import annotations

import pytest

from gtaf_factory.sandbox.command_builder import (
    assert_safe_create_args,
    build_create_args,
    resolve_limits,
)
from gtaf_factory.sandbox.errors import SandboxFailureCategory
from gtaf_factory.sandbox.mounts import CacheSpec, build_mounts, parse_cache_label
from gtaf_factory.sandbox.network import NetworkPlan
from gtaf_factory.sandbox.policies import NetworkMode, factory_project_dir
from tests.sandbox.unit.conftest import Scenario, make_spec
from tests.sandbox.unit.test_policy_and_builder import _with, expect, pairs
from tests.sandbox.unit.test_runner import runner_for

PROJECT = factory_project_dir()
LABEL = "pub:/cache/pub:PUB_CACHE"
CACHE = CacheSpec(volume="ai-factory-cache-pub", path="/cache/pub", env="PUB_CACHE")


def _args(workspace, policy, *, writable=False, cache=CACHE):
    spec = make_spec(workspace)
    mounts = build_mounts(
        workspace.resolve(),
        policy,
        git_read_only=True,
        uid=10001,
        gid=10001,
        project_dir=PROJECT,
        cache=cache,
        cache_writable=writable,
    )
    return build_create_args(
        spec=spec,
        policy=policy,
        image="ai-factory-sandbox:0.1.0",
        limits=resolve_limits(spec, policy),
        mounts=mounts,
        network=NetworkPlan(mode=NetworkMode.NONE, docker_network="none"),
        env={},
        secret_env={},
        uid=10001,
        gid=10001,
        project_dir=PROJECT,
    ).args


# ----- the label --------------------------------------------------------------------------


def test_the_label_names_the_volume_the_path_and_the_variable():
    assert parse_cache_label(LABEL) == CACHE


@pytest.mark.parametrize("value", [None, "", "  "])
def test_no_label_means_no_cache(value):
    assert parse_cache_label(value) is None


@pytest.mark.parametrize(
    "value",
    [
        "pub:/workspace/pub:PUB_CACHE",  # not under /cache
        "pub:/cache/../etc:PUB_CACHE",
        "pub:/cache/pub",  # no variable
        "Pub:/cache/pub:PUB_CACHE",  # volume names are lowercase
        "pub:/cache/pub:pub_cache",  # variable names are upper case
        "pub:/cache/pub:PUB_CACHE,source=/etc",  # nothing may ride along
        "a b:/cache/pub:PUB_CACHE",
    ],
)
def test_a_malformed_label_is_refused_not_ignored(value):
    expect(SandboxFailureCategory.POLICY_VIOLATION, parse_cache_label, value)


# ----- the mount --------------------------------------------------------------------------


def test_the_cache_is_a_read_only_named_volume_by_default(workspace, policy):
    mounts = [v for f, v in pairs(_args(workspace, policy)) if f == "--mount"]
    assert mounts[-1] == "type=volume,source=ai-factory-cache-pub,target=/cache/pub,readonly"
    assert sum(1 for m in mounts if m.startswith("type=bind")) == 2  # workspace and its .git


def test_an_install_container_gets_it_writable(workspace, policy):
    mounts = [v for f, v in pairs(_args(workspace, policy, writable=True)) if f == "--mount"]
    assert mounts[-1] == "type=volume,source=ai-factory-cache-pub,target=/cache/pub"


def test_no_cache_means_no_volume_mount(workspace, policy):
    mounts = [v for f, v in pairs(_args(workspace, policy, cache=None)) if f == "--mount"]
    assert not any(m.startswith("type=volume") for m in mounts)


def test_the_safety_check_accepts_the_cache_mount(workspace, policy):
    assert_safe_create_args(_args(workspace, policy), policy, PROJECT)
    assert_safe_create_args(_args(workspace, policy, writable=True), policy, PROJECT)


@pytest.mark.parametrize(
    "mount",
    [
        "type=volume,source=pgdata,target=/cache/pub",  # not one of ours
        "type=volume,source=ai-factory-cache-pub,target=/etc",  # not under /cache
        "type=volume,source=ai-factory-cache-pub,target=/workspace",
        "type=volume,source=ai-factory-cache-pub,target=/cache/pub,volume-subpath=x",
        "type=volume,source=ai-factory-cache-pub,target=/cache/pub,volume-opt=type=nfs",
        "type=volume,source=ai-factory-cache-pub,target=/cache/pub,volume-driver=evil",
        "type=tmpfs,target=/cache/pub",
        "type=npipe,source=//./pipe/docker_engine,target=/cache/pub",
    ],
)
def test_any_other_mount_is_refused(workspace, policy, mount):
    args = _with(_args(workspace, policy, cache=None), "--mount", mount)
    expect(SandboxFailureCategory.POLICY_VIOLATION, assert_safe_create_args, args, policy, PROJECT)


def test_a_second_cache_volume_is_refused(workspace, policy):
    args = _with(
        _args(workspace, policy),
        "--mount",
        "type=volume,source=ai-factory-cache-npm,target=/cache/npm,readonly",
    )
    expect(SandboxFailureCategory.POLICY_VIOLATION, assert_safe_create_args, args, policy, PROJECT)


# ----- the runner -------------------------------------------------------------------------


def _create_args(cli) -> list[str]:
    return next(a for op, a in cli.calls if op == "create")


def test_the_runner_mounts_the_cache_and_sets_the_variable(workspace, policy, clock, sink):
    runner, cli = runner_for(policy, Scenario(cache_label=LABEL), clock, sink)
    runner.run(make_spec(workspace))
    args = _create_args(cli)
    assert "type=volume,source=ai-factory-cache-pub,target=/cache/pub,readonly" in args
    assert "PUB_CACHE=/cache/pub" in args


def test_the_install_run_may_write_to_the_cache(workspace, policy, clock, sink):
    runner, cli = runner_for(policy, Scenario(cache_label=LABEL), clock, sink)
    runner.run(make_spec(workspace, network_mode=NetworkMode.PROXY, cache_writable=True))
    args = _create_args(cli)
    assert "type=volume,source=ai-factory-cache-pub,target=/cache/pub" in args
    assert not any(a.startswith("type=volume") and a.endswith(",readonly") for a in args)


def test_a_proxy_run_that_is_not_an_install_only_reads_the_cache(workspace, policy, clock, sink):
    # The coding agent has the proxy network too (to reach its model): it must not fill the cache.
    runner, cli = runner_for(policy, Scenario(cache_label=LABEL), clock, sink)
    runner.run(make_spec(workspace, network_mode=NetworkMode.PROXY))
    assert "type=volume,source=ai-factory-cache-pub,target=/cache/pub,readonly" in _create_args(cli)


def test_the_agent_context_never_gets_a_writable_cache(workspace, policy, clock, sink):
    runner, cli = runner_for(policy, Scenario(cache_label=LABEL), clock, sink)
    runner.run(
        make_spec(workspace, network_mode=NetworkMode.PROXY, cache_writable=True),
        context="harness",
    )
    assert "type=volume,source=ai-factory-cache-pub,target=/cache/pub,readonly" in _create_args(cli)


def test_a_writable_flag_without_the_proxy_network_stays_read_only(workspace, policy, clock, sink):
    runner, cli = runner_for(policy, Scenario(cache_label=LABEL), clock, sink)
    runner.run(make_spec(workspace, cache_writable=True))  # network none
    assert "type=volume,source=ai-factory-cache-pub,target=/cache/pub,readonly" in _create_args(cli)


def test_an_image_without_the_label_gets_no_volume(workspace, policy, clock, sink):
    runner, cli = runner_for(policy, Scenario(), clock, sink)
    runner.run(make_spec(workspace))
    args = _create_args(cli)
    assert not any(a.startswith("type=volume") for a in args)
    assert not any(a.startswith("PUB_CACHE=") for a in args)


def test_a_malformed_label_stops_the_run_before_a_container_exists(workspace, policy, clock, sink):
    runner, cli = runner_for(policy, Scenario(cache_label="pub:/etc:PUB_CACHE"), clock, sink)
    expect(SandboxFailureCategory.POLICY_VIOLATION, runner.run, make_spec(workspace))
    assert not any(op == "create" for op, _ in cli.calls)


def test_one_cache_can_serve_several_tools() -> None:
    """pip and npm share the default image's package cache: one volume, both variables."""
    cache = parse_cache_label("packages:/cache/packages:PIP_CACHE_DIR+NPM_CONFIG_CACHE")

    assert cache is not None
    assert cache.volume == "ai-factory-cache-packages" and cache.path == "/cache/packages"
    assert cache.envs == ("PIP_CACHE_DIR", "NPM_CONFIG_CACHE")


@pytest.mark.parametrize(
    "value",
    [
        "packages:/cache/packages:PIP_CACHE_DIR+",
        "packages:/cache/packages:PIP_CACHE_DIR+lower",
        "packages:/cache/packages:A+B+C+D+E",
    ],
)
def test_a_bad_list_of_variables_is_refused(value: str) -> None:
    expect(SandboxFailureCategory.POLICY_VIOLATION, parse_cache_label, value)
