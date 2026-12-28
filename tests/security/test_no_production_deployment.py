"""Restriction 4: NO production deployment."""

from __future__ import annotations

import importlib
import pkgutil

import pytest

from gtaf_factory.policy_engine import PolicyViolationError
from gtaf_factory.policy_engine.invariants import KNOWN_AGENTS

SHIPPED_PACKAGES = [
    "integrations",
    "sandbox",
    "policy_engine",
    "factory_common",
    "orchestrator",
    "agents",
    "api",
]


def _public_callables():
    for package_name in SHIPPED_PACKAGES:
        package = importlib.import_module(f"gtaf_factory.{package_name}")
        modules = [package]
        for info in pkgutil.walk_packages(package.__path__, prefix=f"gtaf_factory.{package_name}."):
            if info.name.endswith("__main__"):
                continue
            modules.append(importlib.import_module(info.name))
        for module in modules:
            for name in dir(module):
                if name.startswith("_"):
                    continue
                obj = getattr(module, name)
                yield module.__name__, name
                if isinstance(obj, type) and obj.__module__ == module.__name__:
                    for attr in dir(obj):
                        if not attr.startswith("_"):
                            yield f"{module.__name__}.{name}", attr


def test_no_module_exposes_a_deploy_capability():
    offenders = sorted(
        f"{owner}.{name}" for owner, name in _public_callables() if "deploy" in name.lower()
    )
    assert offenders == []


def test_deploy_action_always_denied(policy, policy_events):
    with pytest.raises(PolicyViolationError) as exc:
        policy.check_action("deploy_production", component="orchestrator")
    assert exc.value.rule_id == "action.forbidden"
    assert policy_events.violations()[-1].metadata["details"]["action"] == "deploy_production"


@pytest.mark.parametrize("agent", sorted(KNOWN_AGENTS))
def test_deploy_tool_denied_for_every_agent(policy, policy_events, agent):
    with pytest.raises(PolicyViolationError) as exc:
        policy.check_tool(agent, "deploy")
    assert exc.value.rule_id == "tool.never_allowed"
    assert policy_events.violations()[-1].metadata["details"]["tool"] == "deploy"


def test_deployment_env_names_rejected(policy):
    for name in [
        "DEPLOY_TOKEN",
        "DEPLOY_KEY",
        "CI_DEPLOY_USER",
        "CI_DEPLOY_PASSWORD",
        "deploy_url",
    ]:
        for target in ["factory", "sandbox"]:
            with pytest.raises(PolicyViolationError) as exc:
                policy.check_environment({name: "canary-deploy"}, target=target)
            assert exc.value.rule_id in {
                "credential.production_pattern",
                "credential.sandbox_denied",
            }
            assert "canary-deploy" not in str(exc.value)


def test_deployment_commands_denied_in_every_context(policy):
    for argv in [
        ["deploy"],
        ["kubectl", "apply", "-f", "prod.yaml"],
        ["terraform", "apply"],
        ["helm", "upgrade", "x"],
        ["ansible-playbook", "site.yml"],
        ["aws", "ecs", "deploy"],
        ["gcloud", "app", "deploy"],
        ["az", "webapp", "up"],
    ]:
        for context in ["validation", "agent_shell", "harness"]:
            with pytest.raises(PolicyViolationError) as exc:
                policy.check_command(argv, context=context)
            assert exc.value.rule_id in {"command.denied_executable", "command.not_allowed"}
