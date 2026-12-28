"""``python -m gtaf_factory.engineering.demo_run``: drive one workflow through the whole delivery half.

The HTTP API takes a workflow to ``READY_FOR_IMPLEMENTATION`` (run-pm, approve, run-design).
This driver takes it from there to a Draft merge request: Engineering (Docker + OpenCode),
CI validation, the Reviewer, the bounded correction loop and the Draft MR, using the same
delivery graph (``build_delivery_graph``) the tests exercise, wired to real services.

Inputs: ``--workflow-id`` (for example one produced by the API) or ``--seed-dir`` (a directory
with ``story.json``, ``design.json`` and ``repository.json``, like ``evals/datasets/reading_schedule_story``).
``--start`` re-enters the loop after an interruption (``ci``, ``review``, ``merge_request``):
each step is re-entrant, so a finished CI result or review is reused, never regenerated.

It pushes a feature branch and creates a Draft MR on ``GITLAB_TARGET_PROJECT`` (which must be
on ``ENGINEERING_ALLOWED_PROJECTS``), so ``--allow-push`` is required. It never merges and never
approves: the factory has no such capability.

Exit codes: 0 the workflow ended awaiting human review, 1 it ended anywhere else (the state and
the reason are printed), 2 configuration or usage error.
"""

from __future__ import annotations

import argparse
import os
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver

from gtaf_factory.database.config import settings as app_settings
from gtaf_factory.database.models.artefact import Artefact
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.engineering.delivery import build_delivery_stack, default_repository
from gtaf_factory.engineering.seed import load_dataset, seed_workflow
from gtaf_factory.factory_common.colour import highlight, paint
from gtaf_factory.factory_common.logging_setup import configure_logging, set_correlation_id
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.config_check import ConfigurationInvalid, require_valid_configuration
from gtaf_factory.orchestrator.engineer.run_models import EngineeringSettings
from gtaf_factory.orchestrator.graph.build import build_delivery_graph, run_config
from gtaf_factory.orchestrator.validation_configs.service import ValidationConfigService

EXIT_OK, EXIT_ENDED_ELSEWHERE, EXIT_CONFIG = 0, 1, 2
SUCCESS_STATES = frozenset({WorkflowState.DRAFT_MR_CREATED, WorkflowState.AWAITING_HUMAN_REVIEW})
RECURSION_LIMIT = 60


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m gtaf_factory.engineering.demo_run",
        description="Engineering -> CI -> Review -> Draft MR for one workflow, against GitLab.",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--workflow-id", help="a workflow at READY_FOR_IMPLEMENTATION or later")
    source.add_argument("--seed-dir", type=Path, help="story.json, design.json, repository.json")
    parser.add_argument(
        "--start",
        choices=["engineering", "ci", "review", "merge_request"],
        default="engineering",
        help="re-enter the loop here after an interruption (default: engineering)",
    )
    parser.add_argument(
        "--allow-push",
        action="store_true",
        help="required: the run pushes a branch and opens a Draft MR on GitLab",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="the engineering run was killed or failed: resume it (a presumed-dead run is closed "
        "as a failed attempt, leftovers are cleaned) and continue with CI",
    )
    parser.add_argument(
        "--stale-after-seconds",
        type=int,
        default=3600,
        help="with --resume: a run that left no result and started longer ago than this is "
        "presumed dead (default 3600); a younger one is not resumed, two runs must not work on "
        "one workflow",
    )
    parser.add_argument("--keep-workspace", action="store_true", help="debug: keep the clone")
    return parser.parse_args(argv)


def summarize(db: Any, workflow_id: uuid.UUID) -> tuple[WorkflowState, list[str]]:
    """The workflow's final state and a short human-readable account of what was stored."""
    workflow = db.get(Workflow, workflow_id)
    db.refresh(workflow)
    lines = [
        f"workflow        {workflow_id}",
        f"final state     {workflow.current_state.value}",
        f"iterations      sent back {workflow.iteration_count}x, "
        f"granted {workflow.granted_iterations}",
    ]
    rows: list[Artefact] = ArtefactService(db).get_for_workflow(workflow_id)
    for artefact in sorted(rows, key=lambda a: (a.created_at, a.version)):
        lines.append(f"  artefact      {artefact.type.value:<22} v{artefact.version}")
    transitions = [
        f"{e.event_metadata['from_state']} -> {e.event_metadata['to_state']}"
        for e in AuditService(db).list_for_workflow(workflow_id)
        if e.event_type is AuditEventType.STATE_TRANSITIONED and e.event_metadata
    ]
    lines.append("transitions     " + " | ".join(transitions))
    return workflow.current_state, lines


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    configure_logging(app_settings.log_level)
    set_correlation_id(os.environ.get("FACTORY_CORRELATION_ID"))
    if not args.allow_push:
        print(
            "--allow-push is required: the delivery half pushes a branch and opens a Draft MR.",
            file=sys.stderr,
        )
        return EXIT_CONFIG
    try:
        for problem in require_valid_configuration("delivery"):
            print(paint(f"warning: {problem}", "warn", stream=sys.stderr), file=sys.stderr)
    except ConfigurationInvalid as exc:
        print(paint(str(exc), "fail", stream=sys.stderr), file=sys.stderr)
        return EXIT_CONFIG

    eng = EngineeringSettings()
    gl = GitLabSettings()
    target = gl.require_target_project()
    if target.casefold() not in {p.casefold() for p in eng.allowed_projects}:
        print(f"{target} is not on ENGINEERING_ALLOWED_PROJECTS; refusing to run.", file=sys.stderr)
        return EXIT_CONFIG

    from gtaf_factory.database.session import SessionLocal

    with SessionLocal() as db:
        if args.seed_dir is not None:
            dataset = load_dataset(args.seed_dir)
            seeded = seed_workflow(db, dataset)
            workflow_id = seeded.workflow_id
            repository = dataset.repository_config().model_copy(update={"name": target})
            print(f"Seeded workflow {workflow_id} from {args.seed_dir}")
        else:
            try:
                workflow_id = uuid.UUID(args.workflow_id)
            except ValueError:
                print(
                    paint("--workflow-id must be a UUID", "fail", stream=sys.stderr),
                    file=sys.stderr,
                )
                return EXIT_CONFIG
            # A base branch is checked, never guessed; the repository's validation config decides
            # the sandbox image and test commands, as in a normal workflow.
            repository = default_repository(gl, eng, ValidationConfigService(db))

        stack = build_delivery_stack(
            db, repository=repository, keep_workspace=args.keep_workspace, eng=eng, gl=gl
        )
        deps_engineering, options, graph_deps = stack.deps, stack.options, stack.graph_deps
        start = args.start
        if args.resume:
            from gtaf_factory.orchestrator.engineer.resume import (
                ResumeRefusedError,
                resume_engineering,
            )

            deps_engineering.stale_after_seconds = args.stale_after_seconds
            print(f"Resuming the engineering run of {workflow_id} ...")
            try:
                resumed = resume_engineering(workflow_id, deps=deps_engineering, options=options)
            except ResumeRefusedError as exc:
                print(
                    paint(f"resume refused ({exc.code}): {exc}", "fail", stream=sys.stderr),
                    file=sys.stderr,
                )
                return EXIT_ENDED_ELSEWHERE
            print(f"resumed run {resumed.run_id}: {resumed.status}")
            if resumed.status != "SUCCEEDED":
                db.commit()
                state, lines = summarize(db, workflow_id)
                print(highlight("\n".join(["", *lines])))
                return EXIT_ENDED_ELSEWHERE
            start = "ci"  # the engineering step is done; the loop goes on from CI
        graph = build_delivery_graph(graph_deps, InMemorySaver(), start=start)
        config = run_config(str(workflow_id))
        config["recursion_limit"] = RECURSION_LIMIT
        print(f"Running the delivery loop for {workflow_id} from '{start}' ...")
        graph.invoke({"workflow_id": str(workflow_id)}, config)
        db.commit()
        state, lines = summarize(db, workflow_id)

    print(highlight("\n".join(["", *lines])))
    return EXIT_OK if state in SUCCESS_STATES else EXIT_ENDED_ELSEWHERE


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
