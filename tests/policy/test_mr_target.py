"""The merge request target allowlist (``branches.allowed_mr_targets``) and the action that
marks a Draft MR ready, which is forbidden whatever the YAML says."""

from __future__ import annotations

import pytest

from gtaf_factory.policy_engine import PolicyLoadError, PolicyViolationError
from gtaf_factory.policy_engine.invariants import FORBIDDEN_ACTIONS
from tests.policy_support import RecordingSink, make_engine, mutated_engine


def set_targets(targets, preferred=None):
    def mutate(trees):
        branches = trees["security_policy.yaml"]["branches"]
        branches["allowed_mr_targets"] = targets
        if preferred is None:
            branches.pop("preferred_mr_target", None)
        else:
            branches["preferred_mr_target"] = preferred

    return mutate


def test_the_shipped_policy_lists_dev_main_and_master_and_prefers_main():
    engine = make_engine()

    assert engine.allowed_mr_targets == ("dev", "main", "master")
    assert engine.preferred_mr_target == "main"
    assert engine.repository_base_is_mr_target is True


def switch(value):
    def mutate(trees):
        trees["security_policy.yaml"]["branches"]["allow_repository_base_as_mr_target"] = value

    return mutate


def test_a_repositorys_own_base_branch_is_allowed_without_being_listed():
    sink = RecordingSink()
    engine = make_engine(audit_sink=sink)

    assert engine.check_mr_target("trunk", workflow_id="w1", repository_base="trunk") == "trunk"
    assert sink.violations() == []  # allowed: nothing to audit as a violation


def test_only_that_exact_base_is_allowed_never_another_branch():
    engine = make_engine()

    for target, base in [("Trunk", "trunk"), ("release-9", "trunk"), ("trunk", None), ("x", " ")]:
        with pytest.raises(PolicyViolationError) as exc:
            engine.check_mr_target(target, repository_base=base)
        assert exc.value.rule_id == "mr.target_not_allowed", (target, base)


def test_a_blank_target_is_still_refused_even_if_it_equals_the_base():
    with pytest.raises(PolicyViolationError) as exc:
        make_engine().check_mr_target("", repository_base="")

    assert exc.value.rule_id == "mr.target_missing"


def test_the_switch_can_be_turned_off(tmp_path):
    engine = mutated_engine(tmp_path, switch(False))

    assert engine.repository_base_is_mr_target is False
    with pytest.raises(PolicyViolationError):
        engine.check_mr_target("trunk", repository_base="trunk")
    assert engine.check_mr_target("main", repository_base="trunk") == "main"  # listed: still fine


def test_a_policy_without_the_switch_keeps_the_strict_behaviour(tmp_path):
    def mutate(trees):
        del trees["security_policy.yaml"]["branches"]["allow_repository_base_as_mr_target"]

    engine = mutated_engine(tmp_path, mutate)

    assert engine.repository_base_is_mr_target is False
    with pytest.raises(PolicyViolationError):
        engine.check_mr_target("trunk", repository_base="trunk")


def test_an_allowlisted_target_passes_and_is_returned():
    assert make_engine().check_mr_target("main", workflow_id="w1") == "main"


@pytest.mark.parametrize("target", ["production", "Main"])
def test_a_target_off_the_allowlist_is_a_policy_violation_and_audited(target):
    sink = RecordingSink()
    engine = make_engine(audit_sink=sink)

    with pytest.raises(PolicyViolationError) as exc:
        engine.check_mr_target(target, workflow_id="w1")

    assert exc.value.rule_id == "mr.target_not_allowed"
    (event,) = sink.violations()
    assert event.workflow_id == "w1"


@pytest.mark.parametrize("target", [None, ""])
def test_a_missing_target_is_refused_never_defaulted(target):
    with pytest.raises(PolicyViolationError) as exc:
        make_engine().check_mr_target(target)

    assert exc.value.rule_id == "mr.target_missing"


def test_a_policy_without_the_key_allows_nothing(tmp_path):
    def mutate(trees):
        branches = trees["security_policy.yaml"]["branches"]
        del branches["allowed_mr_targets"]
        del branches["preferred_mr_target"]

    engine = mutated_engine(tmp_path, mutate)

    assert engine.allowed_mr_targets == ()
    with pytest.raises(PolicyViolationError):
        engine.check_mr_target("main")


def test_the_allowlist_can_be_extended(tmp_path):
    engine = mutated_engine(tmp_path, set_targets(["main", "production"]))

    assert engine.check_mr_target("production") == "production"


@pytest.mark.parametrize("bad", [["release/*"], ["main", "main"]])
def test_a_malformed_allowlist_stops_the_policy_from_loading(tmp_path, bad):
    with pytest.raises(PolicyLoadError):
        mutated_engine(tmp_path, set_targets(bad))


def test_marking_a_merge_request_ready_is_a_forbidden_action():
    assert "mark_merge_request_ready" in FORBIDDEN_ACTIONS
    sink = RecordingSink()
    engine = make_engine(audit_sink=sink)

    with pytest.raises(PolicyViolationError) as exc:
        engine.check_action("mark_merge_request_ready", component="gitlab_module", workflow_id="w1")

    assert exc.value.rule_id == "action.forbidden"
    assert len(sink.violations()) == 1


def test_the_preferred_target_is_optional_and_off_by_default(tmp_path):
    engine = mutated_engine(tmp_path, set_targets(["main"]))

    assert engine.preferred_mr_target is None


def test_the_preferred_target_can_be_set_to_any_allowed_branch(tmp_path):
    engine = mutated_engine(tmp_path, set_targets(["main", "staging"], preferred="staging"))

    assert engine.preferred_mr_target == "staging"


@pytest.mark.parametrize(
    ("targets", "preferred"),
    [
        (["main"], "dev"),  # preferred but not allowed
        ([], "dev"),
        (["main", "dev"], "../dev"),  # not a branch name
        (["main", "dev"], "release/*"),
    ],
)
def test_a_preferred_target_that_is_not_allowed_or_not_a_branch_stops_the_policy_loading(
    tmp_path, targets, preferred
):
    with pytest.raises(PolicyLoadError):
        mutated_engine(tmp_path, set_targets(targets, preferred=preferred))
