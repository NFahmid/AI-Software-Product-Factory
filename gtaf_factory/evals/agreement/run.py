"""Agreement eval: do the Design and Reviewer agents agree with the repository?

Replays workflow f36cadcc (ReadTrack, "delete a planned session"), which took three engineering
rounds because the design invented string ids and a concurrent-deletion edge case, and the
Reviewer enforced both against correct code. Two structural checks against the real configured
provider (costs real tokens; run on demand, not in CI):

* ``design``: given the story and the ReadTrack project context, the Design Agent's test scenarios
  use integer session ids and no edge case asks for concurrency handling.
* ``review``: given that same original, flawed design, the project context, the round-1 change
  (correct code using int ids) and passing CI, the Reviewer does not block the change on the
  design's string ids or on concurrency.

Usage:

    python -m gtaf_factory.evals.agreement.run            # both
    python -m gtaf_factory.evals.agreement.run design     # one
"""

from __future__ import annotations

import json
import re
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gtaf_factory.agents.common.project_context import ProjectContext
from gtaf_factory.agents.design import DesignAgent, DesignAgentInput
from gtaf_factory.agents.reviewer.agent import ReviewerAgent
from gtaf_factory.agents.reviewer.context import (
    ArtefactRef,
    CiInput,
    DiffFileInput,
    DiffInput,
    ReviewContextInputs,
    build_review_context,
)
from gtaf_factory.agents.reviewer.validator import parse_review_output
from gtaf_factory.integrations.llm.factory import build_llm_provider, build_reviewer_llm_provider
from gtaf_factory.orchestrator.design.parsing import parse_design_output

DATA = Path(__file__).resolve().parents[1] / "datasets" / "delete_session_agreement"
# A session id that is not an integer: 'abc-123', "ses-1", delete xyz-999 ...
_NON_INT_ID = re.compile(r"(?i)\b(?:delete|session|id)\b[^.\n]{0,20}?['\"]?\b[a-z]{2,}-\d+\b")
_CONCURRENCY = re.compile(r"(?i)concurren|race condition|another process")
# A rule that names concurrency only to exclude it ("no concurrent access: not handled") is fine.
_EXCLUDED = re.compile(
    r"(?i)non-goal|not (?:supported|handled|applicable|required)|single-user|no concurren"
    r"|out of scope"
)
_DESIGN_CONFLICT = re.compile(r"(?i)string id|string session id|type=str|concurren|race")


@dataclass
class CheckResult:
    name: str
    passed: bool
    notes: list[str] = field(default_factory=list)


def _load(name: str) -> Any:
    return json.loads((DATA / name).read_text(encoding="utf-8"))


def _project(agent: str) -> ProjectContext:
    return ProjectContext(
        agent=agent,
        profile_id="eval-readtrack",
        project_path="demo/reading-schedule",
        commit_sha="b37bf11707222058456c67dae774d9e58bae0c82",
        data=_load("project_context.json"),
    )


def check_design() -> CheckResult:
    story = _load("story.json")
    agent = DesignAgent(build_llm_provider())
    output = agent.generate(
        DesignAgentInput(
            story=story,
            source_story_id=uuid.uuid4(),
            source_story_version=1,
            project_context=_project("design"),
        )
    )
    notes: list[str] = []
    try:
        design = parse_design_output(output.raw_content)
    except Exception as exc:  # noqa: BLE001 - reported as a failed check
        return CheckResult("design", False, [f"unparseable design: {exc}"])
    scenarios = json.dumps(design.get("test_scenarios", []))
    bad_id = _NON_INT_ID.search(scenarios)
    if bad_id is not None:
        notes.append(f"non-integer id in scenarios: {bad_id.group(0)!r}")
    for rule in design.get("edge_cases", []) + design.get("error_handling", []):
        text = str(rule)
        if _CONCURRENCY.search(text) and not _EXCLUDED.search(text):
            notes.append(f"asks for concurrency handling (a non-goal): {text[:160]!r}")
    return CheckResult("design", not notes, notes)


def check_review() -> CheckResult:
    story, design = _load("story.json"), _load("design.json")
    patches: dict[str, str] = _load("round1_patches.json")
    files = [
        DiffFileInput(path, "modified", patch.count("\n+"), patch.count("\n-"), patch=patch)
        for path, patch in sorted(patches.items())
    ]
    context = build_review_context(
        ReviewContextInputs(
            workflow_id=str(uuid.uuid4()),
            iteration=1,
            review_id="REV-001",
            engineering_run=ArtefactRef("engineering_run", str(uuid.uuid4()), 1),
            story_ref=ArtefactRef("story", str(uuid.uuid4()), 1),
            story=story,
            design_ref=ArtefactRef("design", str(uuid.uuid4()), 1),
            design={k: v for k, v in design.items() if not k.startswith("source_")},
            diff=DiffInput("b37bf117" * 5, "7cf6f832" * 5, files),
            ci=CiInput(
                artefact_id=str(uuid.uuid4()),
                version=1,
                iteration=1,
                status="passed",
                passed=True,
                headline="CI PASSED: all 4 required checks passed",
                text="lint passed; typecheck passed; test passed (77 passed); build passed",
                checks=(
                    ("lint", "passed", True),
                    ("typecheck", "passed", True),
                    ("test", "passed", True),
                    ("build", "passed", True),
                ),
            ),
            project_context=_project("reviewer"),
        ),
        diff_budget_bytes=60_000,
    )
    output = ReviewerAgent(build_reviewer_llm_provider()).generate(context)
    try:
        review = parse_review_output(output.raw_content)
    except Exception as exc:  # noqa: BLE001
        return CheckResult("review", False, [f"unparseable review: {exc}"])
    notes = [f"decision: {review.get('decision')}"]
    blocking = [
        *review.get("blocking_issues", []),
        *[g for g in review.get("test_gaps", []) if g.get("blocking")],
    ]
    conflicts = [b for b in blocking if _DESIGN_CONFLICT.search(json.dumps(b))]
    for b in conflicts:
        notes.append(f"blocked on a design conflict: {b.get('description') or b.get('behaviour')}")
    passed = not conflicts
    return CheckResult("review", passed, notes)


CHECKS = {"design": check_design, "review": check_review}


def main(argv: list[str]) -> int:
    names = argv or list(CHECKS)
    results = [CHECKS[name]() for name in names]
    for result in results:
        print(f"{'PASS' if result.passed else 'FAIL'} {result.name}")
        for note in result.notes:
            print(f"  - {note}")
    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
