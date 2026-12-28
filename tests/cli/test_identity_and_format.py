"""Who is at the keyboard (resolution order, validation) and how costs are worded."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from gtaf_factory.cli.format import (
    ASCII_GLYPHS,
    UNICODE_GLYPHS,
    cost_text,
    duration,
    glyphs_for,
    tokens,
    usd,
)
from gtaf_factory.cli.identity import ActorError, check_actor, resolve_actor
from gtaf_factory.cli.settings import (
    InvalidTimezoneError,
    config_dir,
    read_config,
    resolve_timezone,
    write_config,
)
from gtaf_factory.orchestrator.costs import SpendTotals

# ----- identity ---------------------------------------------------------------------------


def resolve(tmp_path: Path, flag=None, env=None, ask=None, suggest=lambda: "git@example.org"):  # type: ignore[no-untyped-def]
    return resolve_actor(
        flag, environ=env or {}, config_directory=tmp_path, ask=ask, suggest=suggest
    )


def test_the_flag_wins_over_everything(tmp_path: Path) -> None:
    write_config(tmp_path, {"actor_id": "saved@example.org"})
    got = resolve(tmp_path, flag="flag@example.org", env={"FACTORY_ACTOR_ID": "env@example.org"})
    assert (got.actor_id, got.source) == ("flag@example.org", "--actor")


def test_the_environment_wins_over_the_saved_config(tmp_path: Path) -> None:
    write_config(tmp_path, {"actor_id": "saved@example.org"})
    got = resolve(tmp_path, env={"FACTORY_ACTOR_ID": "  env@example.org "})
    assert (got.actor_id, got.source) == ("env@example.org", "FACTORY_ACTOR_ID")


def test_the_saved_config_is_used_without_asking(tmp_path: Path) -> None:
    write_config(tmp_path, {"actor_id": "saved@example.org"})

    def never(message: str, suggestion: str | None) -> str:
        raise AssertionError("must not prompt")

    got = resolve(tmp_path, ask=never)
    assert (got.actor_id, got.source) == ("saved@example.org", "saved config")


def test_first_run_prompts_with_the_git_email_suggested_and_saves_the_answer(
    tmp_path: Path,
) -> None:
    seen: list[str | None] = []

    def ask(message: str, suggestion: str | None) -> str:
        seen.append(suggestion)
        return "  Dana Reader  "

    got = resolve(tmp_path, ask=ask)
    assert (got.actor_id, got.source) == ("Dana Reader", "prompt")
    assert seen == ["git@example.org"]
    assert read_config(tmp_path)["actor_id"] == "Dana Reader"
    assert resolve(tmp_path).source == "saved config"  # next time nobody is asked


def test_a_blank_answer_is_asked_again_and_then_refused(tmp_path: Path) -> None:
    answers = iter(["", "   ", "dana"])
    assert resolve(tmp_path, ask=lambda m, s: next(answers)).actor_id == "dana"
    with pytest.raises(ActorError):
        resolve(tmp_path / "other", ask=lambda m, s: "")  # three blanks


def test_with_no_terminal_and_no_identity_it_says_how_to_give_one(tmp_path: Path) -> None:
    with pytest.raises(ActorError, match="--actor"):
        resolve(tmp_path)


@pytest.mark.parametrize("flag", ["", "   "])
def test_a_blank_flag_or_variable_is_refused_like_a_blank_header(tmp_path: Path, flag: str) -> None:
    with pytest.raises(ActorError, match="blank"):
        resolve(tmp_path, flag=flag)


@pytest.mark.parametrize("name", ["orchestrator", "system", "reviewer", "ai-agent", "ci-bot"])
def test_the_systems_own_identities_cannot_decide_a_gate(tmp_path: Path, name: str) -> None:
    with pytest.raises(ActorError, match="human"):
        resolve(tmp_path, flag=name)
    with pytest.raises(ActorError):
        check_actor(name)


def test_a_bad_saved_value_is_not_trusted(tmp_path: Path) -> None:
    write_config(tmp_path, {"actor_id": "orchestrator"})
    got = resolve(tmp_path, ask=lambda m, s: "dana")
    assert (got.actor_id, got.source) == ("dana", "prompt")


def test_the_config_dir_follows_the_platform_or_the_override(tmp_path: Path) -> None:
    assert config_dir({"FACTORY_CONFIG_DIR": str(tmp_path)}) == tmp_path
    assert config_dir({"APPDATA": "C:/A", "XDG_CONFIG_HOME": "/x"}).name == "ai-factory"


def test_an_unreadable_config_is_ignored(tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text("{not json", encoding="utf-8")
    assert read_config(tmp_path) == {}


def test_timezone_setting() -> None:
    assert resolve_timezone(None) is None and resolve_timezone("  ") is None
    assert str(resolve_timezone("Europe/Berlin")) == "Europe/Berlin"
    with pytest.raises(InvalidTimezoneError):
        resolve_timezone("Not/AZone")


# ----- cost wording -----------------------------------------------------------------------


def totals(executions: int, without: int, cost: str = "0", tin: int = 0, tout: int = 0):  # type: ignore[no-untyped-def]
    return SpendTotals(executions, without, Decimal(cost), tin, tout)


def test_full_data_is_an_estimate() -> None:
    assert cost_text(totals(3, 0, "0.0421"), "this month") == "$0.0421 this month (est.)"


def test_partial_data_is_a_lower_bound_naming_the_gap() -> None:
    assert cost_text(totals(5, 3, "0.0421"), "this month") == (
        "≥ $0.0421 this month (3 runs have no cost data)"
    )
    assert "(1 run has no cost data)" in cost_text(totals(2, 1, "0.01"), "all time")


def test_no_cost_data_shows_tokens_and_says_it_was_not_recorded() -> None:
    text = cost_text(totals(4, 4, "0", 12300, 4100), "this month")
    assert text == "12,300 tokens in / 4,100 out · cost not recorded this month"
    assert "$" not in text  # never a made-up zero


def test_nothing_ran_is_not_a_missing_cost() -> None:
    assert cost_text(totals(0, 0), "this month") == "$0.0000 this month (no runs)"


def test_ascii_glyphs_for_plain_output_and_legacy_encodings() -> None:
    assert cost_text(totals(2, 1, "0.01"), "x", ASCII_GLYPHS).startswith(">= $0.0100")
    assert glyphs_for("utf-8") is UNICODE_GLYPHS
    assert glyphs_for("cp1252") is ASCII_GLYPHS
    assert glyphs_for("utf-8", plain=True) is ASCII_GLYPHS
    assert glyphs_for(None) is ASCII_GLYPHS


def test_formatters_never_turn_unknown_into_zero() -> None:
    assert usd(None) == "unknown" and tokens(None) == "unknown"
    assert usd(Decimal("0")) == "$0.0000"
    assert duration(None) == "-" and duration(75) == "1m 15s" and duration(3700) == "1h 01m"
