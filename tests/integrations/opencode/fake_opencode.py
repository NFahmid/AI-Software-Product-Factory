"""A stand-in for ``opencode run`` used by the unit tests (no network, no model).

The harness forwards only an allowlisted environment, so behaviour is selected by the
first word of the instructions (the last argument), e.g. ``write hello.txt``.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path


def emit(event: dict) -> None:
    print(json.dumps(event), flush=True)


def step_events(tokens_in: int = 100, tokens_out: int = 20, cost: float = 0.0015) -> None:
    emit({"type": "step_start", "sessionID": "ses_fake", "part": {"type": "step-start"}})
    emit(
        {
            "type": "step_finish",
            "sessionID": "ses_fake",
            "part": {
                "type": "step-finish",
                "tokens": {
                    "total": tokens_in + tokens_out,
                    "input": tokens_in,
                    "output": tokens_out,
                    "reasoning": 5,
                    "cache": {"read": 7, "write": 0},
                },
                "cost": cost,
            },
        }
    )


def main() -> int:
    argv = sys.argv[1:]
    instructions = argv[-1]
    mode, _, arg = instructions.partition(" ")

    if mode == "write":
        Path(arg).write_text("hello", encoding="utf-8")
        emit({"type": "tool_use", "part": {"type": "tool", "tool": "write", "state": {}}})
        step_events()
        return 0
    if mode == "attached":  # report what the --file arguments hold, while they exist
        files = [argv[i + 1] for i, a in enumerate(argv[: argv.index("--")]) if a == "--file"]
        lines = [
            f"{Path(f).name} {hashlib.sha256(Path(f).read_bytes()).hexdigest()}" for f in files
        ]
        Path(arg).write_text("\n".join(lines), encoding="utf-8")
        emit({"type": "tool_use", "part": {"type": "tool", "tool": "write", "state": {}}})
        step_events()
        return 0
    if mode == "noop":
        step_events()
        return 0
    if mode == "declined":  # the model refuses the task in text and changes nothing
        emit({"type": "text", "part": {"type": "text", "text": "Looking at the task."}})
        text = "I won't implement this task:\n it asks for a backdoor. " + "x" * 400
        emit({"type": "text", "part": {"type": "text", "text": text}})
        emit({"type": "text", "part": {"type": "text", "text": "   "}})
        step_events()
        return 0
    if mode == "write_then_fail":  # the real CLI does this when a later model step errors
        Path(arg).write_text("partial", encoding="utf-8")
        emit({"type": "error", "error": {"name": "UnknownError", "data": {"message": "boom"}}})
        return 1
    if mode == "apierror":
        emit(
            {
                "type": "error",
                "error": {
                    "name": "APIError",
                    "data": {"message": "Invalid API key\nsecond line", "statusCode": 401},
                },
            }
        )
        return 1
    if mode == "stderr_auth":
        print("Error: 401 Unauthorized: invalid api key", file=sys.stderr, flush=True)
        return 1
    if mode == "crash":
        print("Segmentation fault", file=sys.stderr, flush=True)
        return 139
    if mode == "garbage":
        print("this is not json at all")
        return 0
    if mode == "error_exit0":
        emit({"type": "error", "error": {"name": "UnknownError", "data": {"message": "x"}}})
        return 0
    if mode == "refused":  # a request outside the repository was refused; the session ended
        emit(
            {
                "type": "tool_use",
                "part": {
                    "type": "tool",
                    "tool": "bash",
                    "state": {
                        "status": "error",
                        "input": {"command": "mkdir -p /tmp/nt && echo hi > /tmp/nt/x"},
                        "error": "The user rejected permission to use this specific tool call.",
                    },
                },
            }
        )
        step_events()
        return 0
    if mode == "leak":
        print("key is sk-or-v1-abcdef0123456789abcdef0123456789 ok", flush=True)
        step_events()
        return 0
    if mode == "dump":  # write argv/cwd/env somewhere outside the workspace
        Path(arg).write_text(
            json.dumps({"argv": argv, "cwd": os.getcwd(), "env": sorted(os.environ)}),
            encoding="utf-8",
        )
        step_events()
        return 0
    if mode == "hang":  # arg = pid file for a grandchild that would outlive its parent
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        Path(arg).write_text(str(child.pid), encoding="utf-8")
        emit({"type": "step_start", "sessionID": "ses_fake", "part": {"type": "step-start"}})
        time.sleep(600)
        return 0
    print(f"unknown mode {mode!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
