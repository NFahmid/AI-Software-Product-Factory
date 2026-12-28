"""The runtime check (validation_engine/runtime) end to end on a tiny HTTP app.

The real runner script runs on the host Python in place of the sandbox; the app is a stdlib
server in a git repository with a base and a head commit.
"""

from __future__ import annotations

import shlex
import socket
import subprocess
import sys
from pathlib import Path

from gtaf_factory.schemas.ci_result import CheckStatus
from gtaf_factory.validation_engine.checks.gates import GateMode
from gtaf_factory.validation_engine.runtime.check import (
    behaviour_diff,
    evaluate,
    parse_trace,
    runtime_check,
    scenarios_from_design,
)

SERVER = """\
import json, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer

BOOK = {book!r}

class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/books/1":
            body, status = json.dumps({{"title": BOOK}}), 200
        elif self.path == "/summary" and {has_summary}:
            body, status = json.dumps({{"events": 3}}), 200
        elif self.path == "/slow":
            time.sleep(5)
            body, status = "late", 200
        else:
            body, status = "not found", 404
        self.send_response(status)
        self.end_headers()
        self.wfile.write(body.encode())
    def log_message(self, *a):
        pass

HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
"""


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _run_in_sandbox(argv: list[str], workspace: Path) -> tuple[int | None, str]:
    argv = [sys.executable if a == "python3" else a for a in argv]
    done = subprocess.run(argv, cwd=workspace, capture_output=True, text=True, timeout=120)
    return done.returncode, done.stdout + done.stderr


def _repo(tmp_path: Path, head_book: str) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "server.py").write_text(
        SERVER.format(book="Book one", has_summary=False), encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "server.py").write_text(
        SERVER.format(book=head_book, has_summary=True), encoding="utf-8"
    )
    _git(repo, "commit", "-q", "-am", "head")
    return repo, base


DESIGN = {
    "test_scenarios": [
        {
            "scenario_id": "S1",
            "intent": "preserved_behaviour",
            "runtime_steps": [
                {"action": "request", "target": "GET /books/1"},
                {"action": "expect_text", "value": "Book one"},
            ],
        },
        {
            "scenario_id": "S2",
            "intent": "new_behaviour",
            "runtime_steps": [
                {"action": "request", "target": "GET /summary"},
                {"action": "expect_status", "value": "200"},
            ],
        },
        {"scenario_id": "S3", "steps": ["no runtime steps: not run"]},
    ]
}


def _check(repo: Path, base: str, port: int, story: dict | None = None):  # type: ignore[no-untyped-def]
    return runtime_check(
        mode=GateMode.ADVISORY,
        runtime={
            "driver": "http",
            "start": f"{shlex.quote(Path(sys.executable).as_posix())} server.py {port}",
            "port": port,
            "ready_timeout": 20,
            "hang_seconds": 2,
            "error_patterns": [r"Traceback \(most recent"],
        },
        design=DESIGN,
        story=story,
        run_in_sandbox=_run_in_sandbox,
        base_branch=None,
        base_candidates=[base],
    )


def test_scenarios_come_from_runtime_steps_only() -> None:
    assert [s["id"] for s in scenarios_from_design(DESIGN)] == ["S1", "S2"]


def test_an_undeclared_change_to_preserved_behaviour_is_reported(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, head_book="Book ONE (renamed)")
    check = _check(repo, base, _port())
    assert check is not None
    result, findings = check(repo)
    rules = sorted(f["rule"] for f in findings)
    # S1 changed on the head (undeclared) and its expectation fails; S2 shows the new behaviour.
    assert rules == ["RT-04", "RT-10"], findings
    assert result.status is CheckStatus.FAILED and result.required is False
    assert _git(repo, "status", "--porcelain") == ""  # base code put back, head restored


def test_a_declared_change_and_a_clean_change(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, head_book="Book one")
    result, findings = _check(repo, base, _port())(repo)  # type: ignore[misc]
    assert findings == [] and result.status is CheckStatus.PASSED
    # The same S1 difference, declared by the story, is not an RT-10.
    head = {
        "scenarios": [{"id": "S1", "steps": [{"action": "request", "status": 200, "text": "b"}]}]
    }
    base_trace = {
        "scenarios": [{"id": "S1", "steps": [{"action": "request", "status": 200, "text": "a"}]}]
    }
    scenarios = [{"id": "S1", "intent": "preserved_behaviour"}]
    assert behaviour_diff(head, base_trace, scenarios, ["S1"], blocking=False) == []
    assert [f.rule for f in behaviour_diff(head, base_trace, scenarios, [], blocking=False)] == [
        "RT-10"
    ]


def test_hangs_crashes_and_error_logs_are_findings() -> None:
    trace = {
        "started": True,
        "server_log": "Traceback (most recent call last):\n  boom",
        "scenarios": [
            {
                "id": "S1",
                "steps": [
                    {"action": "request", "target": "GET /slow", "timed_out": True, "text": ""},
                    {"action": "request", "target": "GET /x", "status": 200, "server_exited": 1},
                ],
            }
        ],
    }
    rules = sorted(f.rule for f in evaluate(trace, [r"Traceback \(most recent"], blocking=False))
    assert rules == ["RT-01", "RT-02", "RT-03"]
    assert [f.rule for f in evaluate({"started": False, "scenarios": []}, [], blocking=False)] == [
        "RT-01"
    ]
    assert parse_trace("noise only") is None
