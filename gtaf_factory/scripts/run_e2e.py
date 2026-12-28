"""``python -m gtaf_factory.scripts.run_e2e``: drive one real workflow, from a problem statement to a Draft MR.

The first half goes through the HTTP API (``POST /workflows``, ``run-pm``, ``run-design``, polling
``GET /workflows/{id}``). The API has no endpoint for the delivery half (Engineering, CI, Review,
Draft MR), so that half runs as ``python -m gtaf_factory.engineering.demo_run`` while this script polls the API
and prints every state change.

Rules this script keeps:
* Product approval is a human's. At ``AWAITING_PRODUCT_APPROVAL`` it prints the story and the
  request to send with your own identity, then only waits. It never calls an approve, reject or
  revise endpoint, and has no flag that would.
* It never raises the correction-loop limit or the budget. A run that exceeds ``--budget-usd``, or
  one that uses a model that does not contain ``--require-model``, is stopped.
* It stops at ``AWAITING_HUMAN_REVIEW``. Nothing is merged, approved or un-drafted here.

``--workflow-id`` continues an existing workflow from its current state.

Exit codes: 0 reached AWAITING_HUMAN_REVIEW, 1 ended anywhere else, 2 usage / preflight failure,
3 stopped by the budget or model guard, 4 timed out waiting for the human approval.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from gtaf_factory.factory_common.logging_setup import new_correlation_id

EXIT_OK, EXIT_ENDED_ELSEWHERE, EXIT_USAGE, EXIT_GUARD, EXIT_APPROVAL_TIMEOUT = 0, 1, 2, 3, 4
SUCCESS = {"AWAITING_HUMAN_REVIEW"}
# States from which the workflow cannot continue without a human or at all.
STOPPED = {
    "PRODUCT_REJECTED",
    "FAILED",
    "CANCELLED",
    "HUMAN_INTERVENTION_REQUIRED",
    "AWAITING_HUMAN_REVIEW",
}
# Where engineering.demo_run re-enters the delivery loop for a workflow that is already past
# READY_FOR_IMPLEMENTATION (each of its steps reuses finished work).
DELIVERY_START = {
    "READY_FOR_IMPLEMENTATION": "engineering",
    "CHANGES_REQUIRED": "engineering",
    "ENGINEERING_RUNNING": "engineering",
    "CI_RUNNING": "ci",
    "REVIEW_RUNNING": "review",
    "REVIEW_PASSED": "merge_request",
    "DRAFT_MR_CREATED": "merge_request",
}
#: States from which the engineering run is resumed (killed while running, or failed), not re-run.
RESUME_STATES = {"ENGINEERING_RUNNING", "FAILED"}
REPORT_DIR = Path("reports/e2e")


def now() -> str:
    return datetime.now().astimezone().strftime("%H:%M:%S")


def _say_kind(text: str) -> str | None:
    """The colour a progress line gets: red for a stop or failure, yellow for a time-out, green for
    a finished step; None for the rest (its PASS / FAILED words are still highlighted)."""
    lowered = text.lower()
    if text.startswith(("STOP", "refusing")) or "failed" in lowered.split(":")[0]:
        return "fail"
    if "timed out" in lowered:
        return "warn"
    if " finished in " in lowered:
        return "pass"
    return None


def say(message: str) -> None:
    from gtaf_factory.factory_common.colour import highlight, paint
    from gtaf_factory.factory_common.redaction import redact

    text = redact(message)
    kind = _say_kind(text)
    shown = paint(text, kind) if kind else highlight(text)
    print(f"{paint(f'[{now()}]', 'muted')} {shown}", flush=True)


class Api:
    def __init__(self, base_url: str, timeout: float) -> None:
        self.http = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout)

    def state(self, workflow_id: str) -> dict[str, Any]:
        response = self.http.get(f"/workflows/{workflow_id}")
        response.raise_for_status()
        return response.json()

    def get(self, path: str) -> dict[str, Any]:
        response = self.http.get(path)
        if response.status_code >= 400:
            raise RuntimeError(f"GET {path} -> {response.status_code}: {response.text[:600]}")
        return response.json()

    def post(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        response = self.http.post(path, json=body)
        if response.status_code >= 400:
            raise RuntimeError(f"POST {path} -> {response.status_code}: {response.text[:600]}")
        return response.json()

    def audit(self, workflow_id: str) -> list[dict[str, Any]]:
        response = self.http.get(f"/workflows/{workflow_id}/audit")
        response.raise_for_status()
        return response.json()["events"]


class StateWatcher(threading.Thread):
    """Prints every state change of the workflow (with a timestamp) while a step runs."""

    def __init__(self, api: Api, workflow_id: str, started: float, last: str | None) -> None:
        super().__init__(daemon=True)
        self.api, self.workflow_id, self.started, self.last = api, workflow_id, started, last
        self.stop_event = threading.Event()

    def run(self) -> None:
        while not self.stop_event.wait(2.0):
            self.poll()

    def poll(self) -> str | None:
        try:
            state = self.api.state(self.workflow_id)["current_state"]
        except Exception:  # a blip must not end the watch; the next poll tries again
            return self.last
        if state != self.last:
            say(f"state {self.last or '-'} -> {state}  (+{time.monotonic() - self.started:.0f}s)")
            self.last = state
        return state

    def stop(self) -> None:
        self.stop_event.set()
        self.join(timeout=5)
        self.poll()


# ----- reading what the run stored (read-only database access) ---------------------------------


def _session():  # type: ignore[no-untyped-def]
    from gtaf_factory.database.session import SessionLocal

    return SessionLocal()


def show_story(workflow_id: uuid.UUID) -> None:
    from gtaf_factory.database.models.artefact import ArtefactType
    from gtaf_factory.orchestrator.artefacts.service import ArtefactService

    with _session() as db:
        service = ArtefactService(db)
        rows = service.get_for_workflow(workflow_id)
        for wanted in (ArtefactType.PRODUCT_OPPORTUNITY, ArtefactType.USER_STORY):
            for row in rows:
                if row.type is wanted:
                    latest = service.get_latest_version(row.artefact_id)
                    print(f"\n=== {wanted.value} v{latest.version} ({latest.artefact_id}) ===")
                    print(json.dumps(latest.content, indent=2, ensure_ascii=False))


def approval_help(base_url: str, workflow_id: str) -> str:
    url = f"{base_url.rstrip('/')}/workflows/{workflow_id}"
    return (
        "\nProduct approval is yours. Review the story above, then approve with your own name:\n\n"
        "  PowerShell:\n"
        f'    Invoke-RestMethod -Method Post -Uri "{url}/approve-product" `\n'
        '      -Headers @{"X-Actor-Id"="<your name>"} -ContentType "application/json" `\n'
        '      -Body \'{"comment":"<why you approve>"}\'\n\n'
        "  bash / curl:\n"
        f"    curl -X POST {url}/approve-product \\\n"
        '      -H "X-Actor-Id: <your name>" -H "Content-Type: application/json" \\\n'
        '      -d \'{"comment":"<why you approve>"}\'\n\n'
        f"  To reject: .../reject-product. To ask for changes: .../request-product-revision "
        "(comment required).\n"
        "This script now waits and continues by itself once the state changes."
    )


def change_set_help(api: Api, base_url: str, workflow_id: str) -> str:
    """What the risky change set holds and how a person decides it (never this script)."""
    try:
        pending = api.get(f"/workflows/{workflow_id}/change-set")
        items = "".join(
            f"  - {i['kind']}: {i['path']}: {i['detail']}\n" for i in pending.get("items", [])
        )
        head = (
            f"\nThe change set on {pending.get('branch')} @ {str(pending.get('commit_sha'))[:12]} "
        )
    except RuntimeError:
        items, head = "", "\nThe change set "
    url = f"{base_url.rstrip('/')}/workflows/{workflow_id}"
    return (
        head + "needs a person before CI runs on it:\n" + items + "\n"
        "Approve (CI runs on it) or reject (comment required; the engineer tries again):\n\n"
        f"    curl -X POST {url}/approve-change-set \\\n"
        '      -H "X-Actor-Id: <your name>" -H "Content-Type: application/json" -d \'{}\'\n'
        f"    curl -X POST {url}/reject-change-set \\\n"
        '      -H "X-Actor-Id: <your name>" -H "Content-Type: application/json" \\\n'
        '      -d \'{"comment":"<what to do instead>"}\'\n\n'
        "This script now waits and continues by itself once the state changes."
    )


def cost_snapshot(workflow_id: uuid.UUID) -> dict[str, Any]:
    """The cost summary (per agent, per run) in the form the guards and the report use.

    The same source as ``GET /workflows/{id}``: ``gtaf_factory.orchestrator.costs``.
    """
    from gtaf_factory.orchestrator.costs import CostSummaryService, render_cost_summary

    with _session() as db:
        cost = CostSummaryService(db).for_workflow(workflow_id)
    rows = [
        {"agent": f"{a.display_name} ({r.label})", "model": r.model, "cost_usd": r.cost_usd}
        for a in cost.agents
        for r in a.runs
    ]
    return {
        "executions": rows,
        "total_cost_usd": float(cost.total_cost_usd),
        "summary": cost.to_dict(),
        "text": render_cost_summary(cost),
    }


def models_ok(snapshot: dict[str, Any], required: str | None) -> list[str]:
    if not required:
        return []
    return [
        f"{r['agent']}: {r['model']}"
        for r in snapshot["executions"]
        if r["model"] and required.lower() not in str(r["model"]).lower()
    ]


def configured_models() -> dict[str, str]:
    from gtaf_factory.database.config import settings

    names = {
        "LLM_MODEL": settings.llm_model,
        "OPENCODE_MODEL": settings.opencode_model,
        "REVIEWER_LLM_MODEL": settings.reviewer_llm_model,
    }
    for i, fallback in enumerate(m for m in settings.llm_fallback_models.split(",") if m.strip()):
        names[f"LLM_FALLBACK_MODELS[{i}]"] = fallback.strip()
    return names


# ----- steps -----------------------------------------------------------------------------------


def run_delivery(
    api: Api,
    watcher: StateWatcher,
    workflow_id: uuid.UUID,
    start: str,
    *,
    budget_usd: float | None,
    require_model: str | None,
    log_path: Path,
    resume_stale_after: int | None = None,
) -> tuple[int, str]:
    # One id for the whole delivery process: every line it logs carries it (and this one says so).
    correlation_id = new_correlation_id()
    argv = [
        sys.executable,
        "-u",
        "-m",
        "gtaf_factory.engineering.demo_run",
        "--workflow-id",
        str(workflow_id),
        "--start",
        start,
        "--allow-push",
    ]
    if resume_stale_after is not None:
        argv += ["--resume", "--stale-after-seconds", str(resume_stale_after)]
    say(f"delivery: {' '.join(argv[2:])} (correlation id {correlation_id})")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            env={**os.environ, "FACTORY_CORRELATION_ID": correlation_id},
        )

        def pump() -> None:
            from gtaf_factory.factory_common.redaction import redact

            assert proc.stdout is not None
            for line in proc.stdout:
                clean = redact(line.rstrip())
                log.write(clean + "\n")
                log.flush()
                print(f"    | {clean}", flush=True)

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        guard = 0
        while proc.poll() is None:
            time.sleep(5)
            snapshot = cost_snapshot(workflow_id)
            wrong = models_ok(snapshot, require_model)
            if wrong:
                say(f"STOP: model outside the allowed family '{require_model}': {wrong}")
                guard = EXIT_GUARD
            elif budget_usd is not None and snapshot["total_cost_usd"] > budget_usd:
                say(f"STOP: cost {snapshot['total_cost_usd']} USD is over the budget {budget_usd}")
                guard = EXIT_GUARD
            if guard:
                proc.terminate()
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    proc.kill()
                break
        reader.join(timeout=10)
    return guard or proc.returncode or 0, str(log_path)


def print_timeline(api: Api, workflow_id: str) -> list[dict[str, Any]]:
    events = [
        e
        for e in api.audit(workflow_id)
        if e["event_type"] in {"STATE_TRANSITIONED", "STATE_TRANSITION"} and e.get("metadata")
    ]
    out = []
    print("\nState transitions (from the audit log):")
    previous: datetime | None = None
    for e in events:
        at = datetime.fromisoformat(e["timestamp"])
        took = f"+{(at - previous).total_seconds():.0f}s" if previous else ""
        meta = e["metadata"]
        print(
            f"  {at.astimezone().strftime('%H:%M:%S')}  {meta.get('from_state')} -> "
            f"{meta.get('to_state')}  {took}"
        )
        out.append({"at": e["timestamp"], **{k: meta.get(k) for k in ("from_state", "to_state")}})
        previous = at
    return out


def print_costs(snapshot: dict[str, Any]) -> None:
    print("\n" + snapshot["text"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m gtaf_factory.scripts.run_e2e", description=__doc__
    )
    parser.add_argument("--title", help="workflow title (with --description or --description-file)")
    parser.add_argument("--description", help="the problem statement")
    parser.add_argument("--description-file", type=Path, help="read the problem statement here")
    parser.add_argument("--context", help="optional extra context for the PM Agent")
    parser.add_argument("--workflow-id", help="continue this workflow instead of creating one")
    parser.add_argument("--repo", required=True, help="GitLab project path (must be configured)")
    parser.add_argument("--budget-usd", type=float, help="stop the run above this cost")
    parser.add_argument("--require-model", default="deepseek", help="only models containing this")
    parser.add_argument("--api-url", default="http://localhost:8000")
    parser.add_argument("--approval-timeout", type=float, default=3600, help="seconds to wait")
    parser.add_argument("--request-timeout", type=float, default=900, help="seconds per API call")
    parser.add_argument(
        "--stale-after-seconds",
        type=int,
        default=3600,
        help="a workflow found in ENGINEERING_RUNNING (or FAILED after an engineering run) is "
        "resumed; a run younger than this is presumed alive and not touched",
    )
    parser.add_argument("--skip-preflight", action="store_true", help="debug only")
    args = parser.parse_args(argv)

    description = args.description
    if args.description_file:
        description = args.description_file.read_text(encoding="utf-8").strip()
    if not args.workflow_id and not (args.title and description):
        parser.error("give --title and --description / --description-file, or --workflow-id")

    # Preflight first: nothing is created or paid for if it fails.
    if not args.skip_preflight:
        from gtaf_factory.scripts.preflight import main as preflight

        flags = ["--repo", args.repo, "--budget-usd", str(args.budget_usd or 1_000_000)]
        if preflight(flags) != 0:
            return EXIT_USAGE
    bad = {
        name: model
        for name, model in configured_models().items()
        if args.require_model and args.require_model.lower() not in model.lower()
    }
    if bad:
        say(f"refusing to start: models outside '{args.require_model}': {bad}")
        return EXIT_USAGE

    api = Api(args.api_url, args.request_timeout)
    try:
        httpx.get(f"{args.api_url.rstrip('/')}/health", timeout=10).raise_for_status()
    except Exception as exc:
        say(
            f"the API is not reachable at {args.api_url}: {type(exc).__name__}. Start it with: "
            ".venv/bin/python -m uvicorn api.main:app"
        )
        return EXIT_USAGE

    started = time.monotonic()
    started_at = datetime.now(UTC)
    if args.workflow_id:
        workflow_id = args.workflow_id
        say(f"continuing workflow {workflow_id}")
    else:
        created = api.post(
            "/workflows",
            {
                "title": args.title,
                "description": description,
                "source": "human",
                **({"context": args.context} if args.context else {}),
            },
        )
        workflow_id = created["workflow_id"]
        say(f"workflow created: {workflow_id} ({created['current_state']})")

    wf_uuid = uuid.UUID(workflow_id)
    state = api.state(workflow_id)["current_state"]
    watcher = StateWatcher(api, workflow_id, started, None)
    watcher.start()
    exit_code = EXIT_ENDED_ELSEWHERE
    log_path = REPORT_DIR / f"{workflow_id}.delivery.log"

    def step(name: str, call: Callable[[], Any]) -> Any:
        say(f"{name} ...")
        t0 = time.monotonic()
        try:
            return call()
        finally:
            say(f"{name} finished in {time.monotonic() - t0:.0f}s")

    try:
        for _ in range(12):  # a bound: every pass must move the workflow on
            state = api.state(workflow_id)["current_state"]
            if state in {"NEW", "PM_RUNNING"}:
                step("run-pm", lambda: api.post(f"/workflows/{workflow_id}/run-pm"))
            elif state == "AWAITING_PRODUCT_APPROVAL":
                show_story(wf_uuid)
                print(approval_help(args.api_url, workflow_id), flush=True)
                waited = time.monotonic()
                while api.state(workflow_id)["current_state"] == "AWAITING_PRODUCT_APPROVAL":
                    if time.monotonic() - waited > args.approval_timeout:
                        say("timed out waiting for the product approval; the workflow is intact")
                        return EXIT_APPROVAL_TIMEOUT
                    time.sleep(3)
            elif state == "AWAITING_CHANGE_APPROVAL":
                # A risky change set (deleted tests, install scripts, dependencies) waits for a
                # person before CI. Like product approval, this script never decides it.
                print(change_set_help(api, args.api_url, workflow_id), flush=True)
                waited = time.monotonic()
                while api.state(workflow_id)["current_state"] == "AWAITING_CHANGE_APPROVAL":
                    if time.monotonic() - waited > args.approval_timeout:
                        say("timed out waiting for the change-set decision; the workflow is intact")
                        return EXIT_APPROVAL_TIMEOUT
                    time.sleep(3)
            elif state in {"APPROVED_FOR_DESIGN", "DESIGN_RUNNING", "DESIGN_COMPLETE"}:
                step("run-design", lambda: api.post(f"/workflows/{workflow_id}/run-design"))
            elif state in RESUME_STATES:
                code, _ = run_delivery(
                    api,
                    watcher,
                    wf_uuid,
                    "engineering",
                    budget_usd=args.budget_usd,
                    require_model=args.require_model,
                    log_path=log_path,
                    resume_stale_after=args.stale_after_seconds,
                )
                if code == EXIT_GUARD:
                    exit_code = EXIT_GUARD
                    break
                if api.state(workflow_id)["current_state"] == "AWAITING_CHANGE_APPROVAL":
                    continue  # the next pass shows the change set and waits for a person
                break
            elif state in DELIVERY_START:
                code, _ = run_delivery(
                    api,
                    watcher,
                    wf_uuid,
                    DELIVERY_START[state],
                    budget_usd=args.budget_usd,
                    require_model=args.require_model,
                    log_path=log_path,
                )
                if code == EXIT_GUARD:
                    exit_code = EXIT_GUARD
                    break
                if api.state(workflow_id)["current_state"] == "AWAITING_CHANGE_APPROVAL":
                    continue  # the next pass shows the change set and waits for a person
                break
            else:
                break
    except RuntimeError as exc:
        say(f"API step failed: {exc}")
    finally:
        watcher.stop()

    final = api.state(workflow_id)
    timeline = print_timeline(api, workflow_id)
    snapshot = cost_snapshot(wf_uuid)
    print_costs(snapshot)
    if exit_code != EXIT_GUARD:
        exit_code = EXIT_OK if final["current_state"] in SUCCESS else EXIT_ENDED_ELSEWHERE
    summary = {
        "workflow_id": workflow_id,
        "repo": args.repo,
        "final_state": final["current_state"],
        "started_at": started_at.isoformat(),
        "total_seconds": round(time.monotonic() - started, 1),
        "iteration_count": final["iteration_count"],
        "timeline": timeline,
        "costs": snapshot["summary"],
        "artefacts": final["artefacts"],
    }
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    out = REPORT_DIR / f"{workflow_id}.json"
    out.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    say(f"final state {final['current_state']}; summary written to {out}")
    return exit_code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
