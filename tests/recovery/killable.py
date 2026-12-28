"""A delivery run that dies on purpose (test-only; run as ``python -m tests.recovery.killable``).

It builds the same loop environment as ``tests/review_loop/support.py`` (real database, real state
machine, real steps, real git against a local bare remote; fake harness, CI sandbox and Reviewer
model) against the database named in ``DATABASE_URL``, runs the delivery graph, and at the chosen
point calls ``os._exit(137)``: no ``finally`` block, no exception handler, no cleanup runs, exactly
like SIGKILL. What the database, the remote and the disk hold afterwards is what a real kill leaves.

Arguments (one JSON object): ``root`` (a directory the parent also knows), ``kill_at``, and for a
fresh run nothing else. ``kill_at`` is one of:

* ``engineering_before_push``: inside the coding harness, after it wrote its files;
* ``engineering_after_push``: right after the real push, before the run is recorded;
* ``ci``: inside the first CI check;
* ``review``: inside the Reviewer's model call;
* ``none``: runs to the end.

It prints one JSON line (the workflow id and the bare remote) before it starts working, so the
parent knows what to look at even though this process never exits normally.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.database.session import engine
from tests.review_loop.support import (
    LoopEnv,
    SequencedHarness,
    attempt_files,
    make_loop_env,
    review_passed,
)


def die(where: str) -> None:
    print(f"KILLING {where}", flush=True)
    os._exit(137)


def arm(env: LoopEnv, kill_at: str) -> None:
    run_env = env.run_env
    if kill_at == "engineering_before_push":
        harness = run_env.harness
        original = harness.run

        def run(task: Any, workspace: Path) -> Any:
            original(task, workspace)  # the agent wrote its files ...
            die(kill_at)  # ... and the process dies before anything is committed

        harness.run = run  # type: ignore[method-assign]
    elif kill_at == "engineering_after_push":
        gitlab = run_env.deps.gitlab
        original_push = gitlab._target.push_branch

        def push(workspace: Any) -> Any:
            original_push(workspace)  # the branch really reaches the remote ...
            die(kill_at)  # ... and the process dies before the run is recorded

        gitlab._target.push_branch = push
    elif kill_at == "ci":
        sandbox = env.ci_sandbox
        sandbox.run = lambda spec, context="validation": die(kill_at)  # type: ignore[method-assign]
    elif kill_at == "review":
        env.llm.complete = lambda *a, **k: die(kill_at)  # type: ignore[method-assign]
    elif kill_at != "none":
        raise SystemExit(f"unknown kill point {kill_at!r}")


def main(argv: list[str]) -> int:
    options = json.loads(argv[0])
    root = Path(options["root"])
    kill_at = options["kill_at"]
    start = options.get("start", "engineering")
    with Session(engine) as db:
        env = make_loop_env(
            root,
            db,
            review_answers=[review_passed()],
            harness=SequencedHarness([attempt_files(1), attempt_files(2), attempt_files(3)]),
        )
        db.commit()  # the seeded workflow is real and committed before anything runs
        print(
            json.dumps(
                {
                    "workflow_id": str(env.workflow_id),
                    "bare": str(env.run_env.bare),
                    "root": str(root),
                }
            ),
            flush=True,
        )
        arm(env, kill_at)
        env.run_graph(start=start, recursion_limit=40)
        print(f"FINISHED {env.workflow.current_state}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
