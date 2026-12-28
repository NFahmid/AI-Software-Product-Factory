"""Test helpers for building PolicyEngine instances from fixture policy files."""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from gtaf_factory.factory_common.audit import AuditEvent
from gtaf_factory.policy_engine import PolicyEngine

FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "policies"
VALID_DIR = FIXTURE_ROOT / "valid"
BROKEN_DIR = FIXTURE_ROOT / "broken"
# A workspace root that never contains the fixture directories.
TEST_WORKSPACE_ROOT = Path(tempfile.gettempdir()) / "ai-factory-test-workspaces"


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def emit(self, event: AuditEvent) -> None:
        self.events.append(event)

    def types(self) -> list[str]:
        return [e.event_type for e in self.events]

    def violations(self) -> list[AuditEvent]:
        return [e for e in self.events if e.event_type == "policy.violation"]


class NullSink:
    def emit(self, event: AuditEvent) -> None:
        return None


def valid_trees() -> dict[str, dict[str, Any]]:
    return {
        path.name: yaml.safe_load(path.read_text(encoding="utf-8"))
        for path in sorted(VALID_DIR.glob("*.yaml"))
    }


def write_policy_dir(
    target: Path,
    mutate: Callable[[dict[str, dict[str, Any]]], None] | None = None,
    raw: dict[str, str] | None = None,
) -> Path:
    """Copy the valid fixture to ``target``, optionally mutating parsed trees or
    replacing whole files with raw text."""
    target.mkdir(parents=True, exist_ok=True)
    for path in VALID_DIR.glob("*.yaml"):
        shutil.copyfile(path, target / path.name)
    if mutate is not None:
        trees = valid_trees()
        mutate(trees)
        for name, tree in trees.items():
            (target / name).write_text(yaml.safe_dump(tree, sort_keys=False), encoding="utf-8")
    for name, text in (raw or {}).items():
        (target / name).write_text(text, encoding="utf-8")
    return target


def make_engine(
    directory: Path = VALID_DIR,
    *,
    audit_sink: Any | None = None,
    workspace_root: Path = TEST_WORKSPACE_ROOT,
) -> PolicyEngine:
    return PolicyEngine.from_directory(
        directory, audit_sink=audit_sink or NullSink(), workspace_root=workspace_root
    )


def mutated_engine(
    tmp_path: Path,
    mutate: Callable[[dict[str, dict[str, Any]]], None],
    *,
    audit_sink: Any | None = None,
) -> PolicyEngine:
    return make_engine(write_policy_dir(tmp_path / "policy", mutate), audit_sink=audit_sink)
