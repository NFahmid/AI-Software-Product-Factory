"""Quality metrics for the factory's own output (WS7), computed from stored artefacts only.

The audit of six Flutter merge requests measured, by hand, what the factory never measured about
itself: tests that pass on the old code, behaviour changed without being declared, "met" verdicts
resting on a CI check name, re-indented files, invented names in stories, and defects a person
found after delivery. These are the same measurements, read from what every workflow stores:

* ``CI_RESULT.ui_findings`` (the HostCheck findings: ``DH-`` diff hygiene, ``TD-`` tests on base,
  ``RT-`` runtime, ``UI-``/``VIS-`` UI checks);
* ``REVIEW_REPORT.criteria_results`` (what each "met" verdict cites);
* ``USER_STORY.grounding`` (the names the story uses that the profile does not know);
* ``HUMAN_FEEDBACK`` (defects found after delivery, by the stage that should have caught them).

Pure functions over ``(type, content, created_at)`` rows, plus thin readers over the database.
No model call, nothing written.
"""

from __future__ import annotations

import re
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact, ArtefactType

#: Rules that mean "behaviour changed without the story declaring it".
UNDECLARED_RULES = frozenset({"TD-02", "RT-10"})
#: Rules that mean "a test does not tell the new code from the old".
NON_DISCRIMINATING_RULES = frozenset({"TD-01"})
#: Diff hygiene: noise (whitespace-only churn).
NOISE_RULES = frozenset({"DH-01"})
_RULE_PREFIX_RE = re.compile(r"^([A-Z]+)-")
_TEST_PATH_RE = re.compile(
    r"(^|/)(tests?|spec|__tests__|integration_test)/|_test\.|\.test\.|\.spec\.|test_"
)
_LINE_REF_RE = re.compile(r":\d+(-\d+)?$")


@dataclass
class WorkflowQuality:
    """The metrics of one workflow (``None`` when the workflow has nothing to measure)."""

    workflow_id: str
    iterations: int = 0
    findings_by_prefix: dict[str, int] = field(default_factory=dict)
    undeclared_changes: int = 0
    non_discriminating_tests: int = 0
    diff_noise_files: int = 0
    met_verdicts: int = 0
    met_with_verified_evidence: int = 0
    grounding_unknowns: int = 0
    grounding_conflicts: int = 0
    escaped_defects: int = 0
    escaped_by_stage: dict[str, int] = field(default_factory=dict)
    human_verdict: str | None = None
    review_decision: str | None = None
    #: How many times people asked the factory to answer review comments on its Draft MR.
    revision_rounds: int = 0

    @property
    def verified_evidence_share(self) -> float | None:
        """Share of "met" verdicts that cite an implementation line and a test file."""
        return self.met_with_verified_evidence / self.met_verdicts if self.met_verdicts else None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["verified_evidence_share"] = self.verified_evidence_share
        return data


def _is_test_ref(ref: str) -> bool:
    return bool(_TEST_PATH_RE.search(ref.replace("\\", "/")))


def verified_met(refs: Sequence[str]) -> bool:
    """A "met" verdict is verified when it cites a production ``path:line`` and a test file.

    A CI check name ("test") or a file without a line says only that something ran or changed.
    """
    files = [r for r in refs if "/" in r or "." in r.split(":")[0]]
    has_test = any(_is_test_ref(r) for r in files)
    has_impl = any(not _is_test_ref(r) and _LINE_REF_RE.search(r) for r in files)
    return has_test and has_impl


def _latest(rows: Sequence[tuple[ArtefactType, Mapping[str, Any], datetime]], kind: ArtefactType):  # type: ignore[no-untyped-def]
    mine = [r for r in rows if r[0] is kind]
    return max(mine, key=lambda r: r[2])[1] if mine else None


def metrics_from_rows(
    workflow_id: str, rows: Sequence[tuple[ArtefactType, Mapping[str, Any], datetime]]
) -> WorkflowQuality:
    q = WorkflowQuality(workflow_id=workflow_id)
    runs = [c for t, c, _ in rows if t is ArtefactType.ENGINEERING_RUN]
    q.iterations = max((int(c.get("iteration") or 0) for c in runs), default=0)

    ci = _latest(rows, ArtefactType.CI_RESULT)
    if ci is not None:
        rules = [str(f.get("rule") or "") for f in ci.get("ui_findings") or []]
        prefixes = Counter(m.group(1) for r in rules if (m := _RULE_PREFIX_RE.match(r)))
        q.findings_by_prefix = dict(sorted(prefixes.items()))
        q.undeclared_changes = sum(r in UNDECLARED_RULES for r in rules)
        q.non_discriminating_tests = sum(r in NON_DISCRIMINATING_RULES for r in rules)
        q.diff_noise_files = sum(r in NOISE_RULES for r in rules)

    review = _latest(rows, ArtefactType.REVIEW_REPORT)
    if review is not None:
        q.review_decision = review.get("decision")
        for result in review.get("criteria_results") or []:
            if result.get("verdict") == "met":
                q.met_verdicts += 1
                q.met_with_verified_evidence += verified_met(
                    [str(r) for r in result.get("evidence_refs") or []]
                )

    story = _latest(rows, ArtefactType.USER_STORY)
    grounding = (story or {}).get("grounding") or {}
    if isinstance(grounding, Mapping):
        q.grounding_unknowns = len(grounding.get("unverified_names") or [])
        q.grounding_conflicts = len(grounding.get("conflicts") or [])

    stages: Counter[str] = Counter()
    for t, content, _ in sorted(rows, key=lambda r: r[2]):
        if t is not ArtefactType.HUMAN_FEEDBACK:
            continue
        q.human_verdict = content.get("verdict")
        for defect in content.get("defects") or []:
            stages[str(defect.get("stage") or "unknown")] += 1
    q.escaped_defects = sum(stages.values())
    q.escaped_by_stage = dict(sorted(stages.items()))
    q.revision_rounds = max(
        (
            int(c.get("revision_round") or 0)
            for t, c, _ in rows
            if t is ArtefactType.MR_REVIEW_FEEDBACK
        ),
        default=0,
    )
    return q


@dataclass
class QualitySummary:
    """Totals over many workflows (``factory audit``)."""

    workflows: int = 0
    reviewed: int = 0
    mean_iterations: float = 0.0
    undeclared_changes: int = 0
    non_discriminating_tests: int = 0
    diff_noise_files: int = 0
    verified_evidence_share: float | None = None
    grounding_unknowns: int = 0
    escaped_defects: int = 0
    escaped_by_stage: dict[str, int] = field(default_factory=dict)
    with_feedback: int = 0
    #: Outcomes of merge requests that ended on GitLab (the verdict of the final ``HUMAN_FEEDBACK``).
    mr_merged_clean: int = 0
    mr_merged_with_fixes: int = 0
    mr_rejected: int = 0
    #: Revision rounds per workflow whose merge request people reviewed (None: none did).
    mean_revision_rounds: float | None = None
    per_workflow: list[WorkflowQuality] = field(default_factory=list)


def summarise(items: Iterable[WorkflowQuality]) -> QualitySummary:
    items = list(items)
    s = QualitySummary(workflows=len(items), per_workflow=items)
    if not items:
        return s
    s.reviewed = sum(q.review_decision is not None for q in items)
    s.mean_iterations = round(sum(q.iterations for q in items) / len(items), 2)
    s.undeclared_changes = sum(q.undeclared_changes for q in items)
    s.non_discriminating_tests = sum(q.non_discriminating_tests for q in items)
    s.diff_noise_files = sum(q.diff_noise_files for q in items)
    met = sum(q.met_verdicts for q in items)
    s.verified_evidence_share = (
        round(sum(q.met_with_verified_evidence for q in items) / met, 3) if met else None
    )
    s.grounding_unknowns = sum(q.grounding_unknowns for q in items)
    stages: Counter[str] = Counter()
    for q in items:
        stages.update(q.escaped_by_stage)
    s.escaped_defects = sum(stages.values())
    s.escaped_by_stage = dict(sorted(stages.items()))
    s.with_feedback = sum(q.human_verdict is not None for q in items)
    s.mr_merged_clean = sum(q.human_verdict == "merged" for q in items)
    s.mr_merged_with_fixes = sum(q.human_verdict == "merged_with_fixes" for q in items)
    s.mr_rejected = sum(q.human_verdict == "rejected" for q in items)
    decided = s.mr_merged_clean + s.mr_merged_with_fixes + s.mr_rejected
    s.mean_revision_rounds = (
        round(sum(q.revision_rounds for q in items) / decided, 2) if decided else None
    )
    return s


def clean_merge_rate(summary: QualitySummary) -> float | None:
    """Share of finished merge requests merged exactly as the factory delivered them."""
    decided = summary.mr_merged_clean + summary.mr_merged_with_fixes + summary.mr_rejected
    return round(summary.mr_merged_clean / decided, 3) if decided else None


def human_fixup_rate(summary: QualitySummary) -> float | None:
    """Share of merged merge requests that people changed before merging."""
    merged = summary.mr_merged_clean + summary.mr_merged_with_fixes
    return round(summary.mr_merged_with_fixes / merged, 3) if merged else None


# -- database readers ---------------------------------------------------------------------------


def workflow_metrics(db: Session, workflow_id: uuid.UUID) -> WorkflowQuality:
    rows = db.scalars(select(Artefact).where(Artefact.workflow_id == workflow_id)).all()
    return metrics_from_rows(
        str(workflow_id), [(a.type, a.content or {}, a.created_at) for a in rows]
    )


def metrics_since(db: Session, since: datetime) -> QualitySummary:
    """Every workflow that stored an engineering run since ``since``."""
    ids = db.scalars(
        select(Artefact.workflow_id)
        .where(Artefact.type == ArtefactType.ENGINEERING_RUN, Artefact.created_at >= since)
        .distinct()
    ).all()
    return summarise(workflow_metrics(db, wf) for wf in ids)


def render_summary(summary: QualitySummary) -> str:
    """Markdown report for ``reports/audit/``."""
    share = (
        f"{summary.verified_evidence_share:.0%}"
        if summary.verified_evidence_share is not None
        else "n/a"
    )
    lines = [
        "# Factory quality audit",
        "",
        f"- Workflows with an engineering run: {summary.workflows} (reviewed: {summary.reviewed})",
        f"- Mean engineering iterations: {summary.mean_iterations}",
        f"- Undeclared behaviour changes found (TD-02, RT-10): {summary.undeclared_changes}",
        f"- Tests that pass on the old code (TD-01): {summary.non_discriminating_tests}",
        f"- Files with whitespace-only churn (DH-01): {summary.diff_noise_files}",
        f'- "met" verdicts citing code and a test: {share}',
        f"- Names in stories the profile does not know: {summary.grounding_unknowns}",
        f"- Defects found by people after delivery: {summary.escaped_defects} "
        f"(feedback on {summary.with_feedback} workflow(s))",
    ]
    clean = clean_merge_rate(summary)
    if clean is not None:
        fixup = human_fixup_rate(summary)
        lines.append(
            f"- Merge requests that ended on GitLab: {summary.mr_merged_clean} merged as delivered, "
            f"{summary.mr_merged_with_fixes} merged after people changed them, "
            f"{summary.mr_rejected} closed unmerged (clean merge rate {clean:.0%}"
            + (f", human fix-up rate {fixup:.0%}" if fixup is not None else "")
            + f", {summary.mean_revision_rounds} revision round(s) per merge request)"
        )
    if summary.escaped_by_stage:
        lines.append(
            "  - by the stage that should have caught them: "
            + ", ".join(f"{k} {v}" for k, v in summary.escaped_by_stage.items())
        )
    lines += [
        "",
        "| Workflow | Iter | Findings | Undeclared | TD-01 | DH-01 | Met verified | Unknown names "
        "| Escaped | Review | Human |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for q in summary.per_workflow:
        found = ", ".join(f"{k} {v}" for k, v in q.findings_by_prefix.items()) or "-"
        met = f"{q.met_with_verified_evidence}/{q.met_verdicts}" if q.met_verdicts else "-"
        lines.append(
            f"| {q.workflow_id[:8]} | {q.iterations} | {found} | {q.undeclared_changes} "
            f"| {q.non_discriminating_tests} | {q.diff_noise_files} | {met} "
            f"| {q.grounding_unknowns} | {q.escaped_defects} | {q.review_decision or '-'} "
            f"| {q.human_verdict or '-'} |"
        )
    return "\n".join(lines) + "\n"
