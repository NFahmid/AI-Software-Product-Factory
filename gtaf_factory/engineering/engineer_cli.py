"""``python -m gtaf_factory.engineering.engineer_cli``: run one engineering iteration end to end.

The sandbox, OpenCode and the model API key are real; what the run works on is chosen by
``--repo``:

* ``local`` (default): a throw-away bare repository made from ``evals/fixtures``; pushes
  stay on this machine. Needs Docker, the sandbox image and ``OPENROUTER_API_KEY``.
* ``gitlab``: the configured ``GITLAB_TARGET_PROJECT`` (it must be on
  ``ENGINEERING_ALLOWED_PROJECTS``). Nothing is pushed unless ``--allow-push`` is given;
  without it the run is a dry run (everything except the push).

Inputs: ``--seed`` creates a workflow from the hand-written story and design in
``evals/datasets/reading_schedule_story``; ``--workflow-id`` runs an existing workflow that is
``READY_FOR_IMPLEMENTATION`` (for example one produced by the PM and Design agents).

Exit codes: 0 succeeded, 1 the run failed, 2 configuration/usage error.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
import uuid
from collections.abc import Sequence
from pathlib import Path

from gtaf_factory.agents.engineer.factory import get_harness
from gtaf_factory.database.config import settings as app_settings
from gtaf_factory.engineering.local_remote import (
    create_fixture_remote,
    local_gitlab_service,
    local_gitlab_settings,
)
from gtaf_factory.engineering.seed import DATASET_DIR, load_dataset, seed_workflow
from gtaf_factory.factory_common.colour import highlight, paint
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager
from gtaf_factory.orchestrator.engineer.run import EngineeringDeps, run_engineering
from gtaf_factory.orchestrator.engineer.run_models import (
    EngineeringRunOptions,
    EngineeringRunResult,
    EngineeringSettings,
    TestRunSummary,
)
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.sandbox import DockerCli, DockerRunner, SandboxSettings, build_sandbox_policy

EXIT_OK, EXIT_FAILED, EXIT_CONFIG = 0, 1, 2
CHECKLIST = (
    "Read the diff of the pushed branch (all of it, not only the summary).",
    "Run the tests yourself on the branch.",
    "Check each acceptance criterion by hand against the behaviour.",
    "Check the new tests are meaningful, not trivial (would they fail without the change?).",
    "Check for scope creep: unrelated refactoring, CI or dependency edits, new files.",
    "Note how many attempts were needed and what failed along the way.",
)
ROOT = Path(__file__).resolve().parents[1]


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m gtaf_factory.engineering.engineer_cli",
        description="Run one engineering iteration: Docker, OpenCode, tests, commit, push.",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--seed", action="store_true", help="use the hand-written story + design")
    source.add_argument("--workflow-id", help="a READY_FOR_IMPLEMENTATION workflow (real output)")
    parser.add_argument("--repo", choices=["local", "gitlab"], default="local")
    parser.add_argument("--iteration", type=int, default=1)
    parser.add_argument("--keep-workspace", action="store_true", help="debug: keep the clone")
    parser.add_argument("--dry-run", action="store_true", help="everything except the push")
    parser.add_argument("--allow-push", action="store_true", help="required to push to GitLab")
    parser.add_argument(
        "--host-executor",
        action="store_true",
        help="debug only: run OpenCode on the host instead of in the container",
    )
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    return parser.parse_args(argv)


def format_summary(result: EngineeringRunResult) -> str:
    def tests(summary: TestRunSummary | None) -> str:
        if summary is None:
            return "not run"
        counts = f"passed={summary.tests_passed} failed={summary.tests_failed}"
        verdict = "PASS" if summary.passed else "FAIL"
        return f"{verdict} (exit {summary.exit_code}, {counts}, {summary.duration_seconds}s)"

    lines = [
        "",
        f"Engineering run {result.run_id}: {result.status}",
        f"  workflow        {result.workflow_id} ({result.initial_state} -> {result.final_state})",
        f"  story           {result.story_id}",
        f"  branch          {result.branch}  pushed={result.pushed}",
        f"  commit          {result.commit_sha}",
        f"  changed files   {', '.join(result.changed_files) or '(none)'}",
        f"  baseline tests  {tests(result.baseline)}",
        f"  post-run tests  {tests(result.post_run_tests)}",
        f"  harness         {result.harness_name} {result.harness_status} "
        f"({result.provider}/{result.model})",
        f"  tokens          in={result.input_tokens} out={result.output_tokens} "
        f"cost=${result.estimated_cost_usd}",
        f"  duration        {result.duration_seconds}s",
        f"  traceability    story={result.story_artefact_id} design={result.design_artefact_id}",
        f"                  manifest={result.context_manifest_id}",
        f"                  run={result.engineering_run_artefact_id} "
        f"logs={result.logs_artefact_id}",
        f"  cleanup         {result.cleanup}",
    ]
    if not result.succeeded:
        lines.append(
            f"  FAILED in '{result.failed_phase}': [{result.error_category}] {result.error_message}"
        )
        failure = result.failure or {}
        if failure:
            lines.append(
                f"  classified      {failure.get('category')}.{failure.get('reason')}  "
                f"retryable={failure.get('retryable')}  retries={result.retry_count}"
                f"{' (exhausted)' if failure.get('retries_exhausted') else ''}"
            )
            lines.append(
                f"  next            {result.recommended_action}"
                f"{'  -> a human must decide' if result.needs_human_intervention else ''}; "
                f"restarts from {result.last_valid_state}"
            )
        if result.patch_preserved:
            lines.append("  the diff was preserved in the logs artefact (nothing was committed)")
        if result.handler_errors:
            lines.append(f"  problems while recording the failure: {result.handler_errors}")
    lines += ["", "Manual review checklist:"] + [f"  [ ] {item}" for item in CHECKLIST]
    return "\n".join(lines)


def resolve_push(*, repo: str, dry_run: bool, allow_push: bool) -> tuple[bool, str | None]:
    """Whether to push, and a notice for the user. Pushing to GitLab needs ``--allow-push``;
    without it the run is a dry run. The local remote never leaves this machine."""
    if dry_run:
        return False, None
    if repo == "local" or allow_push:
        return True, None
    return False, "No --allow-push: running as a dry run (nothing is pushed to GitLab)."


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    eng = EngineeringSettings()
    if not app_settings.openrouter_api_key.get_secret_value() and args.host_executor is False:
        print(
            paint("OPENROUTER_API_KEY is not set (.env or environment)", "fail", stream=sys.stderr),
            file=sys.stderr,
        )
        return EXIT_CONFIG
    if args.host_executor:
        app_settings.coding_executor = "host"

    dataset = load_dataset(DATASET_DIR)
    local = args.repo == "local"
    scratch = Path(tempfile.mkdtemp(prefix="ai-factory-local-remote-")) if local else None
    try:
        gl = GitLabSettings()
        workspace_root = gl.factory_workspace_root
        engine = PolicyEngine.from_directory(None, workspace_root=workspace_root)
        sandbox_settings = SandboxSettings(factory_workspace_root=workspace_root)
        cli = DockerCli(
            timeout_seconds=build_sandbox_policy(engine, sandbox_settings).cli_timeout_seconds
        )
        runner = DockerRunner(engine, cli=cli, settings=sandbox_settings)

        gitlab: GitLabService
        allowed = set(eng.allowed_projects)
        if local:
            assert scratch is not None
            bare = create_fixture_remote(ROOT / dataset.repository["local_fixture"], scratch)
            gl = local_gitlab_settings(workspace_root, dataset.repository["local_name"])
            gitlab = local_gitlab_service(bare, gl, engine)
            allowed.add(dataset.repository["local_name"].casefold())
        else:
            gitlab = GitLabService(gl, policy=engine)
        repository = dataset.repository_config(local=local)
        if not local:
            repository = repository.model_copy(update={"name": gl.require_target_project()})

        push, notice = resolve_push(
            repo=args.repo, dry_run=args.dry_run, allow_push=args.allow_push
        )
        if notice:
            print(notice)

        from gtaf_factory.database.session import SessionLocal

        secrets = [
            t.get_secret_value()
            for t in (gl.gitlab_read_token, gl.gitlab_write_token, gl.gitlab_mr_token)
            if t.get_secret_value()
        ]
        if app_settings.openrouter_api_key.get_secret_value():
            secrets.append(app_settings.openrouter_api_key.get_secret_value())
        with SessionLocal() as db:
            if args.seed:
                seeded = seed_workflow(db, dataset)
                workflow_id = seeded.workflow_id
                print(f"Seeded workflow {workflow_id} (story {seeded.story.artefact_id})")
            else:
                try:
                    workflow_id = uuid.UUID(args.workflow_id)
                except ValueError:
                    print(
                        paint("--workflow-id must be a UUID", "fail", stream=sys.stderr),
                        file=sys.stderr,
                    )
                    return EXIT_CONFIG
            deps = EngineeringDeps(
                db=db,
                gitlab=gitlab,
                runner=runner,
                policy=engine,
                workspaces=WorkspaceManager(workspace_root),
                harness=get_harness(
                    app_settings, runner=runner, sandbox_image=eng.engineering_sandbox_image
                ),
                repository=repository,
                allowed_projects=allowed,
                model=app_settings.opencode_model,
                task_timeout_seconds=app_settings.opencode_timeout_seconds,
                sandbox_image=eng.engineering_sandbox_image,
                docker_cli=cli,
                known_secrets=secrets,
            )
            options = EngineeringRunOptions(
                push=push,
                keep_workspace=args.keep_workspace,
                push_on_test_failure=eng.engineering_push_on_test_failure,
            )
            result = run_engineering(workflow_id, args.iteration, deps=deps, options=options)
        print(result.model_dump_json(indent=2) if args.json else highlight(format_summary(result)))
        return EXIT_OK if result.succeeded else EXIT_FAILED
    finally:
        if scratch is not None and not args.keep_workspace:
            shutil.rmtree(scratch, ignore_errors=True)
        elif scratch is not None:
            print(f"Kept the local remote at {scratch}")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
