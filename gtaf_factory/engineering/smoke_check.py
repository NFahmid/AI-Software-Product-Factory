"""``python -m gtaf_factory.engineering.smoke_check``: run the controlled-change pipeline once.

Prints a step table, writes the evidence JSON to ``reports/smoke/`` and exits non-zero
unless the verdict is PASS. Exit codes: 0 PASS, 1 FAIL, 2 configuration/usage error,
3 the evidence report would have contained a secret (nothing was written).
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from gtaf_factory.engineering.composition import Components, build_components
from gtaf_factory.engineering.models import (
    ChangeSpec,
    ControlledChangeRequest,
    PipelineResult,
    StepRecord,
)
from gtaf_factory.engineering.report import (
    DEFAULT_REPORT_DIR,
    SecretInReportError,
    build_evidence,
    write_evidence,
)
from gtaf_factory.factory_common.colour import highlight, paint

SMOKE_TITLE = "smoke-check"
SMOKE_VALIDATION = ["pytest", "-q", "-rA", "-p", "no:cacheprovider"]
EXIT_PASS, EXIT_FAIL, EXIT_CONFIG, EXIT_SECRET = 0, 1, 2, 3


def random_story_id() -> str:
    return f"US-9{random.randint(0, 99999):05d}"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m gtaf_factory.engineering.smoke_check",
        description="Create a temporary branch in the disposable demo repository, push a "
        "controlled change and open a Draft MR, without touching the protected branch.",
    )
    parser.add_argument("--story-id", default=None, help="US-<digits>; default US-9xxxxx")
    parser.add_argument("--mode", choices=["append_test", "append_line"], default="append_test")
    parser.add_argument("--target-file", default="test_app.py")
    parser.add_argument("--no-mr", action="store_true", help="skip the Draft merge request")
    parser.add_argument("--reuse-branch", action="store_true", help="resume an existing branch")
    parser.add_argument("--keep-workspace", action="store_true")
    parser.add_argument("--online-selfcheck", action="store_true")
    parser.add_argument("--json", action="store_true", help="print the evidence JSON")
    parser.add_argument(
        "--report-dir", default=str(DEFAULT_REPORT_DIR), help="where evidence JSON is written"
    )
    return parser.parse_args(argv)


def build_request(args: argparse.Namespace) -> ControlledChangeRequest:
    story_id = args.story_id or random_story_id()
    digits = story_id.split("-")[-1]
    return ControlledChangeRequest(
        workflow_id=f"smoke-{digits}",
        story_id=story_id,
        title=SMOKE_TITLE,
        change=ChangeSpec(mode=args.mode, target_file=args.target_file),
        validation_command=list(SMOKE_VALIDATION),
        if_branch_exists="reuse" if args.reuse_branch else "fail",
        create_draft_mr=not args.no_mr,
        keep_workspace=args.keep_workspace,
    )


def format_steps(steps: Sequence[StepRecord]) -> str:
    width = max([len(s.name) for s in steps] + [4])
    lines = [f"{'step':<{width}}  {'status':<7}  {'seconds':>8}  detail"]
    for step in steps:
        detail = step.error_category or ""
        if step.error_message:
            detail = f"{detail}: {step.error_message[:90]}"
        lines.append(
            f"{step.name:<{width}}  {step.status:<7}  {step.duration_seconds:>8.2f}  {detail}"
        )
    return "\n".join(lines)


def format_summary(result: PipelineResult) -> str:
    lines = [
        f"verdict         : {result.verdict}",
        f"branch          : {result.branch}",
        f"base sha        : {result.base_sha_before} -> {result.base_sha_after}",
        f"commit          : {result.commit_sha}",
        f"remote branch   : {result.remote_branch_sha}",
    ]
    if result.merge_request:
        mr = result.merge_request
        lines.append(
            f"merge request   : !{mr.iid} draft={mr.draft} idempotent={mr.idempotent} {mr.url}"
        )
    if result.failed_step:
        lines.append(
            f"failed step     : {result.failed_step} [{result.error_category}] "
            f"{result.error_message}"
        )
    if result.leftover_artifacts:
        lines.append(
            "leftovers       : " + "; ".join(f"{a.kind}:{a.ref}" for a in result.leftover_artifacts)
        )
    unmet = [k for k, v in result.criteria.items() if v is False]
    if unmet:
        lines.append("unmet criteria  : " + ", ".join(unmet))
    return "\n".join(lines)


def docker_version(components: Components) -> dict[str, Any]:
    try:
        out = components.cli.run(["version", "--format", "{{.Server.Version}} {{.Server.Os}}"])
        return {"docker_server": out.stdout.strip()}
    except Exception:
        return {"docker_server": "unavailable"}


def main(argv: Sequence[str] | None = None, *, components: Components | None = None) -> int:
    args = parse_args(argv)
    try:
        request = build_request(args)
        components = components or build_components(online_selfcheck=args.online_selfcheck)
    except Exception as exc:  # configuration problems: no pipeline run, no evidence
        print(
            paint(f"configuration error: {type(exc).__name__}: {exc}", "fail", stream=sys.stderr),
            file=sys.stderr,
        )
        return EXIT_CONFIG

    result = components.pipeline.run(request)
    evidence = build_evidence(
        result,
        target_project=components.settings.gitlab_target_project,
        events=components.sink.snapshot(),
        extra=docker_version(components),
    )
    try:
        path = write_evidence(
            evidence, known_secrets=components.secrets(), directory=Path(args.report_dir)
        )
    except SecretInReportError as exc:
        print(paint(f"ERROR: {exc}", "fail", stream=sys.stderr), file=sys.stderr)
        return EXIT_SECRET

    if args.json:
        print(json.dumps(evidence, indent=2, sort_keys=True, default=str))
    else:
        print(highlight(format_steps(result.steps)))
        print()
        print(highlight(format_summary(result)))
        print(f"\nevidence: {path}")
    return EXIT_PASS if result.verdict == "PASS" else EXIT_FAIL


if __name__ == "__main__":
    raise SystemExit(main())
