"""Shared fixtures: a PolicyEngine built from tests/fixtures/policies/valid."""

from __future__ import annotations

import logging
import os
from collections.abc import Generator

import pytest

# A developer's .env may hold real ClickUp settings: no test may talk to ClickUp. Set before any
# factory module is imported, because the sync hook is installed when the database session loads.
os.environ["FACTORY_DISABLE_CLICKUP"] = "1"
# Likewise no test may queue a real post-workflow evaluation (a .env may switch it on).
os.environ["FACTORY_DISABLE_SELF_IMPROVE"] = "1"

from gtaf_factory.policy_engine import PolicyEngine
from tests.policy_support import RecordingSink, make_engine


@pytest.fixture(autouse=True)
def _no_repo_profiling(monkeypatch: pytest.MonkeyPatch) -> None:
    """The developer's ``.env`` may hold real GitLab settings; no test may profile a real repo.

    Tests of the repo profile step build ``RepoProfileService`` directly with fakes.
    """
    from gtaf_factory.database.config import settings

    monkeypatch.setattr(settings, "repo_profile_enabled", False)


@pytest.fixture(autouse=True)
def _network_is_always_up(monkeypatch: pytest.MonkeyPatch):
    """No test may probe a real network or wait for one to come back.

    Code that waits for a lost connection (``gtaf_factory.factory_common.network``) asks "is the machine
    online?" after a failure; the connection check is replaced by "yes" for every test, so a
    simulated failure goes through its normal handling. The tests of the waiting itself build their
    own monitor with fakes. A monitor a test installed does not leak into the next one.
    """
    from gtaf_factory.factory_common import network

    monkeypatch.setattr(network, "tcp_connect", lambda host, port, timeout: True)
    network.set_monitor(None)
    yield
    network.set_monitor(None)


@pytest.fixture(autouse=True)
def _logging_stays_on() -> Generator[None, None, None]:
    """The interactive CLI disables logging for its process; that must not reach the next test."""
    yield
    logging.disable(logging.NOTSET)


@pytest.fixture(scope="session")
def engine() -> PolicyEngine:
    """Policy engine with a silent audit sink (shared, immutable)."""
    return make_engine()


@pytest.fixture
def policy_sink() -> RecordingSink:
    return RecordingSink()


@pytest.fixture
def audited_engine(policy_sink: RecordingSink) -> PolicyEngine:
    """Policy engine whose audit events are recorded in ``policy_sink``."""
    return make_engine(audit_sink=policy_sink)
