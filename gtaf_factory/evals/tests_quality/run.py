"""Deterministic detection eval over recorded factory MRs.

Each case is a factory MR with its known defects, recorded in a JSON file you write for your own
repository (``remote``, ``base_sha``, ``profile_expectations`` and ``cases``; the small one in
``tests/evals/test_tests_quality_eval.py`` shows every field). This runner checks which defects the factory's *deterministic* layers now catch, with no model call:

* ``diff_hygiene``: ``gtaf_factory.validation_engine.checks.diff_hygiene`` on the MR's head against its base;
* ``grounding`` (profile facts): the repository profile's outline at the base holds the facts the
  case expects (for example ``Event.year: int?``), i.e. the PM and design were given them.

Defects only detectable by other layers (reviewer, runtime, ...) are counted as "not covered yet",
so the score shows honestly how much is caught before merge.

The target repository is never copied into this repository: it is cloned (or an existing clone is
used) and each MR head is fetched from ``refs/merge-requests/<iid>/head`` at run time.

Usage:

    python -m gtaf_factory.evals.tests_quality.run --dataset <cases.json> --repo <path to a clone of the target repository>
    python -m gtaf_factory.evals.tests_quality.run --dataset <cases.json> --clone-into <empty dir>
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gtaf_factory.agents.repo_profile.code_map import outline
from gtaf_factory.validation_engine.checks.diff_hygiene import analyse

#: The layers this runner exercises; every other ``detectable_by`` value is "not covered yet".
DETERMINISTIC_LAYERS = frozenset({"diff_hygiene", "grounding"})


@dataclass
class DefectResult:
    case: int
    defect_id: str
    detectable_by: list[str]
    detected_by: list[str] = field(default_factory=list)

    @property
    def detected(self) -> bool:
        return bool(self.detected_by)


@dataclass
class EvalReport:
    defects: list[DefectResult]
    profile_facts_found: list[str]
    profile_facts_missing: list[str]

    @property
    def detected(self) -> int:
        return sum(1 for d in self.defects if d.detected)

    def summary(self) -> dict[str, Any]:
        total = len(self.defects)
        covered = [d for d in self.defects if DETERMINISTIC_LAYERS & set(d.detectable_by)]
        return {
            "defects": total,
            "detected": self.detected,
            "detection_rate": round(self.detected / total, 3) if total else 0.0,
            "deterministically_detectable": len(covered),
            "profile_facts_found": self.profile_facts_found,
            "profile_facts_missing": self.profile_facts_missing,
            "per_defect": [
                {"id": d.defect_id, "detected_by": d.detected_by, "detectable_by": d.detectable_by}
                for d in self.defects
            ],
        }


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, timeout=600
    ).stdout.strip()


def _checkout(repo: Path, sha: str, ref: str | None, into: Path) -> Path:
    """A detached worktree of ``sha`` (fetched from ``ref`` first when it is not present)."""
    try:
        _git(repo, "cat-file", "-e", f"{sha}^{{commit}}")
    except subprocess.CalledProcessError:
        if ref is None:
            raise
        _git(repo, "fetch", "-q", "origin", ref)
    target = into / sha[:12]
    _git(repo, "worktree", "add", "-q", "--detach", str(target), sha)
    return target


def evaluate(repo: Path, dataset: dict[str, Any], workdir: Path) -> EvalReport:
    """Run the deterministic layers over every case of ``dataset`` in the clone at ``repo``."""
    base_sha = dataset["base_sha"]
    base = _checkout(repo, base_sha, None, workdir)
    symbols = {e.path: set(e.symbols) for e in outline(base)[0]}
    found: list[str] = []
    missing: list[str] = []
    for expect in dataset.get("profile_expectations", []):
        label = f"{expect['path']}: {expect['symbol']}"
        (found if expect["symbol"] in symbols.get(expect["path"], set()) else missing).append(label)
    grounding_ok = not missing and bool(found)

    results: list[DefectResult] = []
    for case in dataset["cases"]:
        head = _checkout(repo, case["head_sha"], f"refs/merge-requests/{case['mr']}/head", workdir)
        findings = analyse(head, base_sha)
        for defect in case["known_defects"]:
            result = DefectResult(case["mr"], defect["id"], list(defect["detectable_by"]))
            rule = defect.get("rule")
            if "diff_hygiene" in defect["detectable_by"] and rule:
                if any(f.rule == rule and f.path == defect["location"] for f in findings):
                    result.detected_by.append("diff_hygiene")
            if "grounding" in defect["detectable_by"] and grounding_ok:
                # The profile now carries the facts the story/design contradicted; whether the PM
                # and Design use them is measured by the grounding validator (Phase 1, WS2).
                result.detected_by.append("grounding:profile_facts")
            results.append(result)
    return EvalReport(results, found, missing)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m gtaf_factory.evals.tests_quality.run")
    parser.add_argument("--dataset", type=Path, required=True, help="the recorded cases (JSON)")
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--repo", type=Path, help="an existing clone of the target repository")
    where.add_argument("--clone-into", type=Path, help="an empty directory to clone into")
    args = parser.parse_args(argv)
    dataset = json.loads(args.dataset.read_text(encoding="utf-8"))
    repo = args.repo
    if repo is None:
        repo = args.clone_into / "repo"
        subprocess.run(["git", "clone", "-q", dataset["remote"], str(repo)], check=True)
    with tempfile.TemporaryDirectory(prefix="factory-eval-") as tmp:
        try:
            report = evaluate(repo, dataset, Path(tmp))
        finally:
            subprocess.run(["git", "worktree", "prune"], cwd=repo, check=False)
    print(json.dumps(report.summary(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
