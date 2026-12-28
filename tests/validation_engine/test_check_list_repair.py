"""The mechanical repair of a check list that failed its first run: time-outs and offline checks."""

from __future__ import annotations

import yaml

from gtaf_factory.orchestrator.validation_configs.repair import MAX_ROUNDS, repair_check_list
from gtaf_factory.validation_engine import parse_validation_config

HEADER = "# generated for demo\n"
LIST = HEADER + yaml.safe_dump(
    {
        "version": 1,
        "image": "ai-factory-sandbox:0.6.0",
        "checks": [
            {
                "name": "install",
                "command": "pip install --user --no-compile -r requirements.txt",
                "kind": "install",
                "network": "proxy",
                "required": True,
            },
            {
                "name": "test",
                "command": "gradle --offline test",
                "kind": "test",
                "required": True,
                "timeout_seconds": 900,
                "working_directory": "app",
                "memory": "6g",
            },
        ],
    },
    sort_keys=False,
)


def verification(*failed: tuple[str, str]) -> dict:
    return {
        "ok": False,
        "checks": [{"name": n, "command": "x", "outcome": o, "detail": ""} for n, o in failed],
    }


def checks_of(text: str) -> list[dict]:
    return yaml.safe_load(text)["checks"]


def test_a_timeout_doubles_the_limit_up_to_the_ceiling() -> None:
    repair = repair_check_list(LIST, verification(("test", "TIMEOUT")))
    assert repair is not None
    assert checks_of(repair.text)[1]["timeout_seconds"] == 1800
    assert "900s -> 1800s" in repair.changes[0]
    assert repair.text.startswith(HEADER)
    assert repair_check_list(repair.text, verification(("test", "TIMEOUT"))) is None


def test_a_check_that_needs_a_download_is_fetched_once_with_the_network() -> None:
    repair = repair_check_list(LIST, verification(("test", "NETWORK_REFUSED")))
    assert repair is not None
    checks = checks_of(repair.text)
    assert [c["name"] for c in checks] == ["install", "test-fetch", "test"]
    fetch = checks[1]
    assert fetch["command"] == "gradle test"  # online: no --offline
    assert (fetch["network"], fetch["kind"], fetch["required"]) == ("proxy", "install", False)
    assert fetch["working_directory"] == "app" and fetch["memory"] == "6g"
    parse_validation_config(repair.text)  # the revised list is a valid one
    # a second failure of the same check changes nothing: nothing is looped on
    assert repair_check_list(repair.text, verification(("test", "NETWORK_REFUSED"))) is None


def test_flutter_fetch_drops_no_pub() -> None:
    text = LIST.replace("gradle --offline test", "flutter test --no-pub")
    repair = repair_check_list(text, verification(("test", "NETWORK_REFUSED")))
    assert repair is not None and checks_of(repair.text)[1]["command"] == "flutter test"


def test_faults_only_the_image_or_a_person_can_fix_are_not_guessed_at() -> None:
    for outcome in (
        "TOOLCHAIN_MISSING",
        "READONLY_FS",
        "EXEC_DENIED",
        "REJECTED",
        "COMMAND_FAILED",
    ):
        assert repair_check_list(LIST, verification(("test", outcome))) is None
    assert repair_check_list(LIST, verification(("install", "NETWORK_REFUSED"))) is None
    assert repair_check_list(LIST, {"ok": True, "checks": []}) is None
    assert repair_check_list(LIST, None) is None


def test_the_repair_is_bounded() -> None:
    assert MAX_ROUNDS == 2
