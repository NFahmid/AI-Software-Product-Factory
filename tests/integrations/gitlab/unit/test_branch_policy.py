from __future__ import annotations

import pytest

from gtaf_factory.integrations.gitlab.branch_policy import (
    assert_branch_is_writable,
    build_branch_name,
    is_protected,
    slugify_title,
    validate_branch_name,
    validate_ref_name,
)
from gtaf_factory.integrations.gitlab.errors import FailureCategory, GitLabIntegrationError

PROTECTED = {"main", "master", "develop", "production"}


def test_build_branch_name(engine):
    for story, title, expected in [
        ("US-001", "Reading Schedule", "ai-factory/US-001-reading-schedule"),
        ("US-123456", "A", "ai-factory/US-123456-a"),
        ("US-042", "  Add   OAuth!! login  ", "ai-factory/US-042-add-oauth-login"),
        ("US-001", "Café résumé", "ai-factory/US-001-cafe-resume"),
        ("US-001", "日本語", "ai-factory/US-001-feature"),
        ("US-001", "", "ai-factory/US-001-feature"),
        ("US-001", "!!!---!!!", "ai-factory/US-001-feature"),
        ("US-001", "a/b\\c..d", "ai-factory/US-001-a-b-c-d"),
        ("US-001", "x" * 500, "ai-factory/US-001-" + "x" * 40),
    ]:
        name = build_branch_name(story, title, engine)
        assert name == expected
        validate_branch_name(name, engine)


def test_long_title_slug_never_ends_with_dash():
    slug = slugify_title("word " * 30)
    assert len(slug) <= 40 and not slug.endswith("-") and not slug.startswith("-")


def test_bad_story_ids(engine):
    for story in [
        "US-1",
        "US-12",
        "US-1234567",
        "us-001",
        "US001",
        "US-00a",
        "US-001\n",
        "",
        " US-001",
        "US-٠٠١",
    ]:
        with pytest.raises(GitLabIntegrationError) as exc:
            build_branch_name(story, "t", engine)
        assert exc.value.category is FailureCategory.INVALID_INPUT


GOOD = [
    "ai-factory/US-001-x",
    "ai-factory/US-123456-reading-schedule",
    "ai-factory/US-001-a-b-c-1",
]
BAD = [
    "main",
    "master",
    "release/1.0",
    "ai-factory/../main",
    "refs/heads/main",
    "refs/heads/ai-factory/US-001-x",
    "AI-FACTORY/US-001-x",
    "ai-factory/US-001-X",
    "ai-factory/US-001-",
    "ai-factory/US-001--x",
    "ai-factory/US-001-x-",
    "ai-factory/US-01-x",
    "ai-factory/US-001-é",
    "ai-factory/US-001-x y",
    "ai-factory/US-001-x\n",
    "ai-factory/US-001-x\x00",
    "ai-factory/US-001-x\t",
    "-ai-factory/US-001-x",
    "ai-factory/US-001-" + "x" * 100,
    "ai-factory/US-001-x/../y",
    "ai-factory/US-001-x..y",
    "",
    "ai-factory/",
    "/ai-factory/US-001-x",
    "ai-factory/US-001-x.lock",
    "ai-factory/US-001-x/y",
]


@pytest.mark.parametrize("name", GOOD)
def test_validate_accepts(engine, name):
    assert validate_branch_name(name, engine) == name
    assert (
        assert_branch_is_writable(name, engine, base_branch="main", extra_protected=PROTECTED)
        == name
    )


def test_validate_rejects(engine):
    for name in BAD:
        with pytest.raises(GitLabIntegrationError) as exc:
            validate_branch_name(name, engine)
        assert exc.value.category is FailureCategory.INVALID_INPUT


def test_assert_writable_rejects_with_policy_violation(engine):
    for name in BAD:
        with pytest.raises(GitLabIntegrationError) as exc:
            assert_branch_is_writable(name, engine, base_branch="main", extra_protected=PROTECTED)
        assert exc.value.category is FailureCategory.POLICY_VIOLATION


def test_assert_rejects_protected_even_with_valid_shape(engine):
    name = "ai-factory/US-001-x"
    with pytest.raises(GitLabIntegrationError) as exc:
        assert_branch_is_writable(name, engine, extra_protected={name})
    assert exc.value.category is FailureCategory.POLICY_VIOLATION
    assert "protected" in exc.value.message


def test_assert_rejects_base_branch_even_if_not_listed(engine):
    with pytest.raises(GitLabIntegrationError) as exc:
        assert_branch_is_writable("ai-factory/US-001-x", engine, base_branch="ai-factory/US-001-x")
    assert exc.value.category is FailureCategory.POLICY_VIOLATION


def test_assert_rejects_wrong_prefix_when_prefix_customised(tmp_path):
    from tests.policy_support import mutated_engine

    def bot_prefix(trees):
        branches = trees["security_policy.yaml"]["branches"]
        branches["required_prefix"] = "bot/"
        branches["name_pattern"] = "^bot/US-[0-9]{3,6}-[a-z0-9]+(-[a-z0-9]+)*$"

    bot = mutated_engine(tmp_path, bot_prefix)
    with pytest.raises(GitLabIntegrationError):
        assert_branch_is_writable("ai-factory/US-001-x", bot)
    assert build_branch_name("US-001", "x", bot) == "bot/US-001-x"
    assert_branch_is_writable("bot/US-001-x", bot)


def test_is_protected():
    for name, protected, expected in [
        ("main", {"main"}, True),
        ("MAIN", {"main"}, True),
        ("refs/heads/main", {"main"}, True),
        ("release/1.0", {"release/*"}, True),
        ("ai-factory/US-001-x", {"*"}, True),
        ("ai-factory/US-001-x", {"main", "release/*"}, False),
        ("main", {""}, False),
    ]:
        assert is_protected(name, protected) is expected


def test_validate_ref_name_ok():
    for name in ["main", "develop", "release/1.0", "feat_x-1.2"]:
        assert validate_ref_name(name) == name


def test_validate_ref_name_rejects():
    for name in ["", "-x", "a..b", "a b", "a//b", "x/", "x.lock", "a\nb", "~x"]:
        with pytest.raises(GitLabIntegrationError):
            validate_ref_name(name)
