"""Waiting for the network: the monitor's backoff, its events, and every place that uses it.

Nothing here sleeps or opens a socket: the connection check, the clock and the sleep are fakes, and
the "network" is a clock reading (offline until a given time).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from gtaf_factory.agents.engineer.failures import EngineeringFailure, could_be_network
from gtaf_factory.agents.engineer.retry import RetryBudget, RetryLog, run_with_retry
from gtaf_factory.factory_common import network
from gtaf_factory.factory_common.network import NetworkEvent, NetworkMonitor, describe_wait
from gtaf_factory.integrations.gitlab.api_client import GitLabApiClient
from gtaf_factory.integrations.gitlab.errors import GitConflictError, NetworkError
from gtaf_factory.integrations.gitlab.git_runner import GitRunner
from gtaf_factory.integrations.llm.exceptions import LLMConnectionError, LLMTimeoutError
from gtaf_factory.integrations.llm.openrouter import OpenRouterAdapter
from gtaf_factory.integrations.llm.types import LLMMessage, LLMRole
from gtaf_factory.policy_engine.models import RetrySpec


def spec(attempts: int = 2) -> RetrySpec:
    return RetrySpec(
        max_attempts=attempts,
        backoff_base_seconds=1.0,
        backoff_factor=2.0,
        backoff_max_seconds=2.0,
        jitter=False,
        honor_retry_after=False,
    )


class FakeNet:
    """A network that is down until ``up_at`` seconds on a clock only ``sleep`` moves."""

    def __init__(self, up_at: float = 0.0) -> None:
        self.now = 0.0
        self.up_at = up_at
        self.sleeps: list[float] = []
        self.checks = 0

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def connect(self, host: str, port: int, timeout: float) -> bool:
        self.checks += 1
        return self.now >= self.up_at

    def monitor(self, **kwargs: object) -> NetworkMonitor:
        return NetworkMonitor(
            (("a.example", 443), ("b.example", 443)),
            connect=self.connect,
            sleep=self.sleep,
            clock=self.clock,
            **kwargs,  # type: ignore[arg-type]
        )

    def wait(self, reason: str) -> bool:
        return self.monitor().wait_if_offline(reason)


# ----- the monitor ------------------------------------------------------------------------------


def test_an_online_machine_is_not_waited_for() -> None:
    net = FakeNet(up_at=0)
    events: list[NetworkEvent] = []
    remove = network.add_listener(events.append)

    assert net.monitor().wait_if_offline("a GitLab request") is False

    remove()
    assert net.sleeps == [] and events == []


def test_the_backoff_grows_until_the_network_is_back_and_then_the_call_is_repeated() -> None:
    net = FakeNet(up_at=45)  # down for 45 s
    events: list[NetworkEvent] = []
    remove = network.add_listener(events.append)

    again = net.monitor().wait_if_offline("a GitLab request")

    remove()
    assert again is True
    assert net.sleeps == [2, 4, 8, 16, 32]  # checked at 2, 6, 14, 30 s: still down; 62 s: up
    assert [e.kind for e in events] == ["lost", *["waiting"] * 5, "restored"]
    assert events[-1].waited_seconds == 62
    assert events[1].next_check_seconds == 2 and events[5].next_check_seconds == 32


def test_the_backoff_is_capped() -> None:
    monitor = NetworkMonitor(max_delay=60)

    assert [monitor.delay(n) for n in range(1, 9)] == [2, 4, 8, 16, 32, 60, 60, 60]


def test_waiting_stops_after_the_limit_and_the_failure_goes_through() -> None:
    net = FakeNet(up_at=10_000)
    events: list[NetworkEvent] = []
    remove = network.add_listener(events.append)

    again = net.monitor(max_total=30).wait_if_offline("a GitLab request")

    remove()
    assert again is False
    assert sum(net.sleeps) <= 30
    assert events[-1].kind == "gave_up"


def test_one_reachable_host_means_online() -> None:
    reachable = {"b.example"}
    monitor = NetworkMonitor(
        (("a.example", 443), ("b.example", 443)),
        connect=lambda host, port, timeout: host in reachable,
    )

    assert monitor.is_online() is True
    reachable.clear()
    assert monitor.is_online() is False


def test_waiting_can_be_switched_off() -> None:
    net = FakeNet(up_at=10_000)

    assert net.monitor(enabled=False).wait_if_offline("anything") is False
    assert net.checks == 0 and net.sleeps == []


def test_a_listener_that_fails_does_not_change_what_happens() -> None:
    def broken(event: NetworkEvent) -> None:
        raise RuntimeError("the screen is gone")

    net = FakeNet(up_at=3)
    remove = network.add_listener(broken)

    assert net.monitor().wait_if_offline("x") is True

    remove()


def test_events_read_as_plain_sentences() -> None:
    assert "Paused" in describe_wait(NetworkEvent("lost", "a git push"))
    assert "a git push" in describe_wait(NetworkEvent("lost", "a git push"))
    assert "8s" in describe_wait(NetworkEvent("waiting", "x", 3, 14, 8))
    assert "1m 02s" in describe_wait(NetworkEvent("restored", "x", 5, 62))
    assert "Stopped waiting" in describe_wait(NetworkEvent("gave_up", "x", 5, 3700))
    assert "1h 01m" in describe_wait(NetworkEvent("gave_up", "x", 5, 3700))


# ----- the language model -----------------------------------------------------------------------

OK_BODY = {"choices": [{"message": {"content": "hello"}}], "model": "m", "usage": {}}
MESSAGES = [LLMMessage(role=LLMRole.USER, content="hi")]


def llm(handler: Callable[[httpx.Request], httpx.Response], wait: Callable[[str], bool]):
    return OpenRouterAdapter(
        api_key="k",
        default_model="m",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        wait_for_network=wait,
    )


def test_a_model_call_is_repeated_while_the_network_is_down_and_then_succeeds() -> None:
    calls: list[int] = []
    waits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) <= 2:
            raise httpx.ConnectError("Network is unreachable")
        return httpx.Response(200, json=OK_BODY)

    def wait(reason: str) -> bool:
        waits.append(reason)
        return True

    response = llm(handler, wait).complete(MESSAGES)

    assert response.content == "hello"
    assert len(calls) == 3 and len(waits) == 2


def test_a_model_call_that_fails_while_online_is_raised_as_before() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(LLMConnectionError):
        llm(handler, lambda reason: False).complete(MESSAGES)


def test_a_model_timeout_waits_too() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, json=OK_BODY)

    assert llm(handler, lambda reason: True).complete(MESSAGES).content == "hello"
    with pytest.raises(LLMTimeoutError):
        llm(
            lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("slow")), lambda reason: False
        ).complete(MESSAGES)


def sse_ok() -> httpx.Response:
    chunk = {"model": "m", "choices": [{"index": 0, "delta": {"content": "hi"}}]}
    last = {
        "model": "m",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        "usage": {},
    }
    body = f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(last)}\n\ndata: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


def test_a_stream_that_could_not_start_is_asked_again_after_the_wait() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("down")
        return sse_ok()

    items = list(llm(handler, lambda reason: True).stream(MESSAGES))

    assert "hi" in [i for i in items if isinstance(i, str)]
    assert len(calls) == 2


def test_a_stream_cut_after_text_waits_but_still_fails_so_the_caller_starts_a_clean_attempt() -> (
    None
):
    waits: list[str] = []

    class Cut(httpx.SyncByteStream):
        def __iter__(self):  # type: ignore[no-untyped-def]
            chunk = {"model": "m", "choices": [{"index": 0, "delta": {"content": "hi"}}]}
            yield f"data: {json.dumps(chunk)}\n\n".encode()
            raise httpx.ReadError("connection lost")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Cut())

    def wait(reason: str) -> bool:
        waits.append(reason)
        return True

    with pytest.raises(LLMConnectionError):
        list(llm(handler, wait).stream(MESSAGES))

    assert len(waits) == 1  # waited for the network, but text was already out: no splicing


# ----- GitLab -----------------------------------------------------------------------------------


def test_the_gitlab_client_waits_for_the_network_and_does_not_spend_an_attempt() -> None:
    sleeps: list[float] = []
    waits: list[str] = []
    calls: list[int] = []

    class Gl:
        def auth(self) -> None:
            calls.append(1)
            if len(calls) <= 3:  # more failures than the policy's attempts
                import requests

                raise requests.exceptions.ConnectionError("Network is unreachable")

        user = type("U", (), {"id": 1, "username": "bot", "name": "Bot"})()

    client = GitLabApiClient(
        url="https://gitlab.example.com",
        token=SecretStr("t" * 20),
        role="read",
        timeout_seconds=5,
        retry_for=lambda category: spec(2),
        gl=Gl(),
        sleep=sleeps.append,
        wait_for_network=lambda reason: waits.append(reason) or True,
    )

    assert client.get_current_user().username == "bot"
    assert len(calls) == 4 and len(waits) == 3 and sleeps == []
    assert waits[0] == "GitLab get_current_user"


def test_a_gitlab_failure_while_online_still_follows_the_retry_policy() -> None:
    class Gl:
        def auth(self) -> None:
            import requests

            raise requests.exceptions.ConnectionError("refused")

    client = GitLabApiClient(
        url="https://gitlab.example.com",
        token=SecretStr("t" * 20),
        role="read",
        timeout_seconds=5,
        retry_for=lambda category: spec(2),
        gl=Gl(),
        sleep=lambda s: None,
        wait_for_network=lambda reason: False,
    )

    with pytest.raises(NetworkError):
        client.get_current_user()


def test_git_waits_for_the_network_and_repeats_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[str] = []
    outcomes: list[object] = [NetworkError("could not resolve host"), "done"]
    runner = GitRunner(wait_for_network=lambda reason: waits.append(reason) or True)

    def once(self: GitRunner, args, **kwargs):  # type: ignore[no-untyped-def]
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(GitRunner, "_run_once", once)

    assert runner.run(["fetch"], cwd=tmp_path, scratch_dir=tmp_path) == "done"
    assert waits == ["git fetch"]


def test_a_git_failure_that_is_not_the_network_is_never_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[str] = []
    runner = GitRunner(wait_for_network=lambda reason: waits.append(reason) or True)

    def once(self: GitRunner, args, **kwargs):  # type: ignore[no-untyped-def]
        raise GitConflictError("rejected")

    monkeypatch.setattr(GitRunner, "_run_once", once)

    with pytest.raises(GitConflictError):
        runner.run(["push"], cwd=tmp_path, scratch_dir=tmp_path)
    assert waits == []


# ----- the engineering retry executor -----------------------------------------------------------


def run_step(
    fn: Callable[[], object], wait: Callable[[str, EngineeringFailure], bool], **kw: object
):
    retry_spec = spec(2)
    budget = RetryBudget(1)
    log = RetryLog()
    result = run_with_retry(
        "push",
        fn,  # type: ignore[arg-type]
        specs=lambda failure, step: retry_spec if failure.retry_key else None,
        budget=budget,
        log=log,
        network_wait=wait,
        sleep=lambda s: None,
        rng=lambda: 1.0,
        **kw,  # type: ignore[arg-type]
    )
    return result, budget, log


def test_a_step_that_failed_for_lack_of_network_is_run_again_and_costs_nothing() -> None:
    calls: list[int] = []
    waited: list[str] = []

    def step() -> str:
        calls.append(1)
        if len(calls) <= 5:  # far more than the attempts and the budget allow
            raise NetworkError("could not resolve host")
        return "pushed"

    result, budget, log = run_step(step, lambda s, f: waited.append(s) or True)

    assert result == "pushed"
    assert len(calls) == 6 and waited == ["push"] * 5
    assert budget.used == 0 and log.retries == 0


def test_an_online_machine_gets_the_normal_retry_policy() -> None:
    def step() -> str:
        raise NetworkError("could not resolve host")

    with pytest.raises(EngineeringFailure) as caught:
        run_step(step, lambda s, f: False)

    assert caught.value.retries_exhausted is True


def test_only_failures_a_connection_could_cause_are_checked_for_the_network() -> None:
    asked: list[str] = []

    def step() -> str:
        raise GitConflictError("branch exists")

    with pytest.raises(EngineeringFailure):
        run_step(step, lambda s, f: asked.append(s) or True)

    assert asked == []


def test_the_network_checked_failures_are_the_ones_a_connection_can_explain() -> None:
    from gtaf_factory.agents.engineer.failures import classify

    assert could_be_network(classify(NetworkError("x"), "push")) is True
    assert could_be_network(classify(GitConflictError("x"), "push")) is False


def test_the_step_is_reset_after_the_wait_and_only_when_the_network_was_down() -> None:
    order: list[str] = []
    calls: list[int] = []

    def step() -> str:
        calls.append(1)
        if len(calls) == 1:
            raise NetworkError("down")
        return "ok"

    def reset(failure: EngineeringFailure) -> bool:
        order.append("reset")
        return True

    run_step(step, lambda s, f: order.append("wait") or True, reset=reset)

    assert order == ["wait", "reset"]


def test_an_online_failure_runs_the_reset_exactly_once() -> None:
    resets: list[int] = []
    calls: list[int] = []

    def step() -> str:
        calls.append(1)
        if len(calls) == 1:
            raise NetworkError("down")
        return "ok"

    run_step(step, lambda s, f: False, reset=lambda failure: resets.append(1) or True)

    assert resets == [1]  # not once for the network check and again for the retry
