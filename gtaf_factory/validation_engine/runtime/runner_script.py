#!/usr/bin/env python3
"""Runs runtime scenarios inside the sandbox (stdlib only; copied into the checkout's ``.git``).

Input: a JSON file (argv[1]):
  {"driver": "http"|"cli", "start": "<server command>", "port": 8000, "ready_path": "/",
   "ready_timeout": 30, "hang_seconds": 10, "scenarios": [{"id": "...", "steps": [...]}]}
Each step: {"action": "request"|"run"|"wait_idle"|"expect_text"|"expect_absent"|"expect_status",
            "target": "...", "value": "..."}
  request  target "GET /path" (value: request body), records status, body, seconds
  run      target "<command>", records exit code, output, seconds
  expect_* checks the last response/output (recorded, judged by the factory)

Output: one JSON line between the markers, with the trace of every step and the server's log.
No network beyond localhost; every wait is bounded by ``hang_seconds``.
"""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

BEGIN, END = "@@RUNTIME-TRACE-BEGIN@@", "@@RUNTIME-TRACE-END@@"
MAX_TEXT = 4000


def _wait_port(port: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.2)
    return False


def _request(port: int, target: str, body: str, hang: float) -> dict:
    method, _, path = target.partition(" ")
    url = f"http://127.0.0.1:{port}{path or '/'}"
    data = body.encode("utf-8") if body else None
    req = urllib.request.Request(url, data=data, method=method.upper() or "GET")
    if data:
        req.add_header("Content-Type", "application/json")
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=hang) as resp:  # noqa: S310 - localhost only
            text = resp.read().decode("utf-8", errors="replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", errors="replace")
        status = exc.code
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {
            "status": None,
            "text": "",
            "error": type(exc).__name__,
            "seconds": round(time.monotonic() - started, 3),
            "timed_out": "timed out" in str(exc) or isinstance(exc, TimeoutError),
        }
    return {
        "status": status,
        "text": text[:MAX_TEXT],
        "seconds": round(time.monotonic() - started, 3),
    }


def _run(command: str, hang: float) -> dict:
    started = time.monotonic()
    try:
        done = subprocess.run(  # noqa: S603
            shlex.split(command), capture_output=True, text=True, timeout=hang
        )
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        return {
            "exit_code": None,
            "text": out[:MAX_TEXT],
            "timed_out": True,
            "seconds": round(time.monotonic() - started, 3),
        }
    except OSError as exc:
        return {
            "exit_code": None,
            "text": "",
            "error": type(exc).__name__,
            "seconds": round(time.monotonic() - started, 3),
        }
    return {
        "exit_code": done.returncode,
        "text": (done.stdout + done.stderr)[:MAX_TEXT],
        "seconds": round(time.monotonic() - started, 3),
    }


def main() -> int:
    spec = json.load(open(sys.argv[1], encoding="utf-8"))
    hang = float(spec.get("hang_seconds") or 10)
    server = None
    log_path = os.path.join(tempfile.gettempdir(), "runtime-server.log")  # .git is read-only
    trace: dict = {"started": False, "scenarios": [], "server_log": "", "server_exit": None}
    try:
        if spec.get("driver") == "http":
            log = open(log_path, "w", encoding="utf-8")
            server = subprocess.Popen(  # noqa: S603
                shlex.split(spec["start"]), stdout=log, stderr=subprocess.STDOUT
            )
            trace["started"] = _wait_port(int(spec["port"]), float(spec.get("ready_timeout") or 30))
        else:
            trace["started"] = True
        for scenario in spec.get("scenarios", []):
            steps = []
            last: dict = {}
            for step in scenario.get("steps", []):
                action = step.get("action")
                record: dict = {
                    "action": action,
                    "target": step.get("target", ""),
                    "value": step.get("value", ""),
                }
                if action == "request" and trace["started"]:
                    last = _request(
                        int(spec["port"]), step.get("target", ""), step.get("value", ""), hang
                    )
                    record.update(last)
                elif action == "run":
                    last = _run(step.get("target", ""), hang)
                    record.update(last)
                elif action == "wait_idle":
                    time.sleep(min(float(step.get("value") or 0.5), hang))
                elif action in {"expect_text", "expect_absent", "expect_status"}:
                    record["observed_status"] = last.get("status", last.get("exit_code"))
                    record["observed_text"] = last.get("text", "")[:MAX_TEXT]
                steps.append(record)
                if server is not None and server.poll() is not None:
                    record["server_exited"] = server.returncode
                    break
            trace["scenarios"].append({"id": scenario.get("id"), "steps": steps})
    finally:
        if server is not None:
            trace["server_exit"] = server.poll()
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
            try:
                trace["server_log"] = open(log_path, encoding="utf-8", errors="replace").read()[
                    -MAX_TEXT:
                ]
            except OSError:
                pass
        print(BEGIN + json.dumps(trace) + END)
    return 0


if __name__ == "__main__":
    sys.exit(main())
