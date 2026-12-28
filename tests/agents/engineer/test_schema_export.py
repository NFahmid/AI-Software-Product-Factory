"""The checked-in JSON Schemas must match the Pydantic models (the models are the source)."""

from __future__ import annotations

import json

import pytest

from gtaf_factory.agents.engineer.schema_export import (
    SCHEMA_DIR,
    SCHEMA_FILES,
    build_schemas,
    write_schemas,
)

REGENERATE = "run `python -m gtaf_factory.agents.engineer.schema_export` and commit the result"


@pytest.mark.parametrize("name", sorted(SCHEMA_FILES))
def test_checked_in_schema_matches_the_model(name: str) -> None:
    path = SCHEMA_DIR / name
    assert path.is_file(), f"{name} is missing: {REGENERATE}"
    checked_in = json.loads(path.read_text(encoding="utf-8"))
    assert checked_in == build_schemas()[name], f"{name} is stale: {REGENERATE}"


def test_schemas_describe_the_finalized_models() -> None:
    task = build_schemas()["coding_task.schema.json"]
    assert task["additionalProperties"] is False
    for field in ("context_manifest_id", "repository_metadata", "design_spec_ref"):
        assert field in task["properties"]
    for removed in ("design_spec", "repository_instructions"):
        assert removed not in task["properties"]
    result = build_schemas()["coding_result.schema.json"]
    assert {"status", "failure_category", "harness_name", "raw_metadata"} <= set(
        result["properties"]
    )


def test_no_field_can_carry_a_credential() -> None:
    names = " ".join(
        list(build_schemas()["coding_task.schema.json"]["properties"])
        + list(build_schemas()["coding_result.schema.json"]["properties"])
    ).lower()
    for word in ("password", "token_value", "secret", "api_key", "credential", "env"):
        assert word not in names.replace("environ", "")


def test_write_schemas_regenerates_identical_files(tmp_path) -> None:  # type: ignore[no-untyped-def]
    written = write_schemas(tmp_path)
    assert {p.name for p in written} == set(SCHEMA_FILES)
    for path in written:
        assert json.loads(path.read_text(encoding="utf-8")) == json.loads(
            (SCHEMA_DIR / path.name).read_text(encoding="utf-8")
        )
