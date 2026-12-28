"""Shared builders for the context-assembly tests (pure layer: no database)."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from gtaf_factory.agents.engineer.context import (
    ArtefactRef,
    AssemblyInputs,
    ContextBudget,
    RepositoryContext,
    ReviewSource,
)
from gtaf_factory.agents.engineer.models import RepositoryMetadata

SECRET = "sk-or-v1-0123456789abcdef0123456789abcdef"


def budget(**overrides: Any) -> ContextBudget:
    """A budget independent of the developer's environment and .env file."""
    return ContextBudget(_env_file=None, **overrides)  # type: ignore[call-arg]


def story_content(**overrides: Any) -> dict[str, Any]:
    content: dict[str, Any] = {
        "story_id": "US-001",
        "title": "Reschedule a missed session",
        "as_a": "reader",
        "i_want": "to reschedule a missed session",
        "so_that": "I can retain my progress",
        "acceptance_criteria": [
            "The session moves to the selected date.",
            "A past date cannot be selected.",
        ],
    }
    content.update(overrides)
    return content


def design_content() -> dict[str, Any]:
    return {"design_id": "DS-001"}


DESIGN_MARKDOWN = (
    "# Design DS-001 (v1)\n\n- Source story: US-001\n\n## 1. Feature Overview\n\n"
    "Move a missed session to a selected date.\n\n## 2. User Journey\n\n- Open the session.\n"
)


def repository(**overrides: Any) -> RepositoryContext:
    fields: dict[str, Any] = {
        "metadata": RepositoryMetadata(
            name="demo-repo",
            base_branch="main",
            feature_branch="ai-factory/US-001-x",
            languages=["Python"],
        ),
        "marker_files": ["pyproject.toml"],
    }
    fields.update(overrides)
    return RepositoryContext(**fields)


def review_source(
    n: int = 1,
    *,
    decision: str = "changes_required",
    blocking: list[str] | None = None,
    non_blocking: list[str] | None = None,
    test_gaps: list[str] | None = None,
    security: list[str] | None = None,
    age_minutes: int = 0,
    artefact_id: str | None = None,
) -> ReviewSource:
    return ReviewSource(
        artefact_id=artefact_id or f"00000000-0000-0000-0000-00000000000{n}",
        version=1,
        content={
            "review_id": f"REV-00{n}",
            "decision": decision,
            "blocking_issues": blocking if blocking is not None else [f"blocking {n}"],
            "non_blocking_issues": non_blocking if non_blocking is not None else [f"nit {n}"],
            "test_gaps": test_gaps if test_gaps is not None else [f"gap {n}"],
            "security_concerns": security if security is not None else [],
            "summary": f"summary {n}",
            "source_engineering_run_id": "44444444-4444-4444-4444-444444444444",
        },
        created_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=age_minutes),
        content_hash=f"hash-{n}",
    )


def inputs(
    iteration: int = 1, reviews: list[ReviewSource] | None = None, **overrides: Any
) -> AssemblyInputs:
    fields: dict[str, Any] = {
        "workflow_id": "wf-1",
        "iteration": iteration,
        "story_ref": ArtefactRef(artefact_id="story-id", version=2, content_hash="sh"),
        "story": story_content(),
        "design_ref": ArtefactRef(artefact_id="design-id", version=3, content_hash="dh"),
        "design": design_content(),
        "design_markdown": DESIGN_MARKDOWN,
        "reviews": reviews or [],
    }
    fields.update(overrides)
    return AssemblyInputs(**fields)


def run_git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def write_files(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root
