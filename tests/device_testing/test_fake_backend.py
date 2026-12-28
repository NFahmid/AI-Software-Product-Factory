"""The fake backend passes the contract, and the runner's own guarantees."""

from __future__ import annotations

import pytest

from gtaf_factory.device_testing import (
    BackendUnavailable,
    FakeBackend,
    UnknownBackend,
    available_backends,
    create_backend,
    register_backend,
    run_device_tests,
)
from tests.device_testing.contract import BackendContract, FakeClock, request


class TestFakeBackend(BackendContract):
    def make(self, scenario: str):
        return FakeBackend(scenario)

    def test_a_hung_run_is_cancelled(self, tmp_path):
        backend = FakeBackend("hang")
        with pytest.raises(Exception):  # noqa: B017,PT011 - DeviceTestTimeout, checked by contract
            self.run(backend, tmp_path, request(timeout=5))
        assert backend.calls[-1] == "cancel"


def test_call_order_is_preflight_submit_poll_collect(tmp_path):
    backend = FakeBackend("pass", polls_until_done=3)
    run_device_tests(
        backend, request(), tmp_path, poll_interval=0, clock=FakeClock(), sleep=lambda _s: None
    )
    assert backend.calls == ["preflight", "submit", "poll", "poll", "poll", "collect"]


def test_a_backend_that_raises_is_unavailable_not_a_failing_test(tmp_path):
    class Broken(FakeBackend):
        def poll(self, handle):
            raise RuntimeError("socket closed")

    backend = Broken("pass")
    with pytest.raises(BackendUnavailable, match="RuntimeError: socket closed"):
        run_device_tests(
            backend, request(), tmp_path, poll_interval=0, clock=FakeClock(), sleep=lambda _s: None
        )
    assert "cancel" in backend.calls


def test_registry_creates_by_name_and_rejects_unknown_names():
    assert "fake" in available_backends()
    assert isinstance(create_backend("fake", scenario="crash"), FakeBackend)
    with pytest.raises(UnknownBackend, match="nope"):
        create_backend("nope")
    register_backend("fake2", FakeBackend)
    assert "fake2" in available_backends()


def test_unknown_scenario_is_rejected():
    with pytest.raises(ValueError, match="unknown scenario"):
        FakeBackend("sometimes")
