"""A request outside the repository must not end the agent's session.

In a headless run OpenCode cannot ask anyone, so a request it would ask about is auto-rejected, and
a rejection ends the whole session: exit 0, nothing written. A real run died this way after the
agent tried to create a scratch file in ``/tmp``. The adapter now passes deny rules (the agent is
told "a rule prevents this" and carries on), and a run that still ends this way says why.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from gtaf_factory.agents.engineer.models import CodingStatus, FailureCategory
from gtaf_factory.integrations.opencode import OpenCodeHarness
from gtaf_factory.integrations.opencode.env import OPENCODE_CONFIG_VAR, opencode_config_env
from gtaf_factory.integrations.opencode.events import parse_events, permission_refusals
from gtaf_factory.integrations.opencode.runtime import SandboxRuntime
from tests.integrations.opencode.conftest import FAKE_OPENCODE
from tests.integrations.opencode.test_runtime import ENVIRON, RecordingRunner, make_task, repo  # noqa: F401


def rules() -> dict[str, str]:
    return json.loads(opencode_config_env()[OPENCODE_CONFIG_VAR])["permission"]


def test_the_config_denies_outside_requests_and_holds_nothing_secret() -> None:
    env = opencode_config_env()

    assert list(env) == [OPENCODE_CONFIG_VAR]
    assert rules()["external_directory"] == "deny"
    assert "key" not in env[OPENCODE_CONFIG_VAR].lower()


def test_the_sandbox_run_carries_the_rules(repo: Path) -> None:  # noqa: F811
    runner = RecordingRunner(repo)

    OpenCodeHarness(runtime=SandboxRuntime(runner, environ=ENVIRON)).run(make_task(), repo)

    [spec] = runner.specs
    assert json.loads(spec.env[OPENCODE_CONFIG_VAR])["permission"]["external_directory"] == "deny"
    assert OPENCODE_CONFIG_VAR not in spec.secret_env  # a rule, not a secret


def test_the_host_run_carries_the_rules_too(tmp_path: Path) -> None:
    seen = tmp_path.parent / f"{tmp_path.name}-env.json"
    harness = OpenCodeHarness(command=[sys.executable, str(FAKE_OPENCODE)], grace_seconds=1.0)
    task = make_task(instructions=f"dump {seen}")

    harness.run(task, tmp_path)

    assert OPENCODE_CONFIG_VAR in json.loads(seen.read_text("utf-8"))["env"]


def test_a_refused_tool_call_is_found_in_the_event_stream() -> None:
    stream = json.dumps(
        {
            "type": "tool_use",
            "part": {
                "type": "tool",
                "tool": "bash",
                "state": {
                    "status": "error",
                    "input": {"command": "mkdir -p /tmp/nt\n&& echo hi"},
                    "error": "The user rejected permission to use this specific tool call.",
                },
            },
        }
    )
    ok = json.dumps(
        {
            "type": "tool_use",
            "part": {"type": "tool", "tool": "read", "state": {"status": "completed"}},
        }
    )

    refused = permission_refusals(parse_events(stream + "\n" + ok).events)

    assert refused == ["bash: mkdir -p /tmp/nt && echo hi"]


def test_a_rule_refusal_handed_back_to_the_agent_is_found_too() -> None:
    event = {
        "type": "tool_use",
        "part": {
            "type": "tool",
            "tool": "read",
            "state": {
                "status": "error",
                "input": {"filePath": "/etc/passwd"},
                "error": "The user has specified a rule which prevents you from using this "
                "specific tool call.",
            },
        },
    }

    assert permission_refusals([event]) == ["read: /etc/passwd"]


def test_a_run_that_ends_on_a_refusal_says_so_instead_of_just_no_changes(tmp_path: Path) -> None:
    harness = OpenCodeHarness(command=[sys.executable, str(FAKE_OPENCODE)], grace_seconds=1.0)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)

    result = harness.run(make_task(instructions="refused"), tmp_path)

    assert result.status is CodingStatus.NO_CHANGES
    assert result.failure_category is FailureCategory.NO_CHANGES
    assert "a request outside the repository was refused" in (result.failure_reason or "")
    assert "bash: mkdir -p /tmp/nt" in (result.failure_reason or "")


# ----- the real OpenCode, against a stub model --------------------------------------------------

IMAGE_PORT = 28931


class _StubModel(BaseHTTPRequestHandler):
    """Asks for a command in /tmp, then answers in text once it has seen the tool's result."""

    seen: list[list[str]] = []

    def log_message(self, *args: object) -> None:
        pass

    def do_POST(self) -> None:  # noqa: N802 - the http.server hook
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        results = [
            str(m.get("content"))[:200] for m in body.get("messages", []) if m["role"] == "tool"
        ]
        type(self).seen.append(results)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        base = {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "stub"}
        usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
        if not results:
            call = {
                "index": 0,
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "bash",
                    "arguments": json.dumps(
                        {"command": "mkdir -p /tmp/nt && echo hi > /tmp/nt/x", "description": "x"}
                    ),
                },
            }
            delta, finish = {"role": "assistant", "tool_calls": [call]}, "tool_calls"
        else:
            delta, finish = {"role": "assistant", "content": "STUB FINAL ANSWER"}, "stop"
        for choice, extra in (
            ({"index": 0, "delta": delta, "finish_reason": None}, {}),
            ({"index": 0, "delta": {}, "finish_reason": finish}, {"usage": usage}),
        ):
            self.wfile.write(
                b"data: " + json.dumps({**base, "choices": [choice], **extra}).encode() + b"\n\n"
            )
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def _real_opencode_skip() -> str | None:
    if shutil.which("docker") is None:
        return "docker is not installed"
    from gtaf_factory.orchestrator.engineer.run_models import EngineeringSettings

    image = EngineeringSettings().engineering_sandbox_image
    probe = subprocess.run(
        ["docker", "image", "inspect", image], capture_output=True, timeout=60, check=False
    )
    return None if probe.returncode == 0 else f"the sandbox image {image} is not built"


@pytest.mark.docker
@pytest.mark.skipif(_real_opencode_skip() is not None, reason=_real_opencode_skip() or "")
def test_real_opencode_carries_on_after_a_denied_request_but_stops_after_a_rejected_one() -> None:
    """The claim behind the deny rules, checked against OpenCode in the sandbox image."""
    from gtaf_factory.orchestrator.engineer.run_models import EngineeringSettings

    image = EngineeringSettings().engineering_sandbox_image
    try:
        server = ThreadingHTTPServer(("0.0.0.0", IMAGE_PORT), _StubModel)  # noqa: S104
    except OSError:
        pytest.skip(f"port {IMAGE_PORT} is in use")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    provider = {
        "provider": {
            "stub": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Stub",
                "options": {
                    "baseURL": f"http://host.docker.internal:{IMAGE_PORT}/v1",
                    "apiKey": "x",
                },
                "models": {
                    "m": {
                        "name": "m",
                        "tool_call": True,
                        "limit": {"context": 100000, "output": 4000},
                    }
                },
            }
        }
    }

    def run(extra: dict[str, object]) -> tuple[list[list[str]], str]:
        _StubModel.seen = []
        config = {**provider, **extra}
        with tempfile.TemporaryDirectory() as work:
            done = subprocess.run(
                [
                    "docker", "run", "--rm", "--user", "10001:10001",
                    "-e", f"{OPENCODE_CONFIG_VAR}={json.dumps(config)}",
                    "-v", f"{work}:/workspace", "-w", "/workspace",
                    "--tmpfs", "/home/sandbox:uid=10001,mode=0700",
                    "--tmpfs", "/tmp:uid=10001,mode=1777",
                    "--entrypoint", "opencode", image,
                    "run", "--pure", "--dir", "/workspace", "--format", "json",
                    "--model=stub/m", "--", "make a scratch file in /tmp",
                ],
                capture_output=True, text=True, timeout=240, check=False,
            )  # fmt: skip
        return _StubModel.seen, done.stdout

    try:
        rejected_seen, rejected_out = run({})
        if not rejected_seen:
            pytest.skip("the container could not reach the stub model on the host")
        denied_seen, denied_out = run(json.loads(opencode_config_env()[OPENCODE_CONFIG_VAR]))
    finally:
        server.shutdown()

    assert "STUB FINAL ANSWER" not in rejected_out  # today's behaviour: the session just ends
    assert "STUB FINAL ANSWER" in denied_out  # with the rules: the agent is told, and answers
    assert any("prevents you" in result for seen in denied_seen for result in seen)
