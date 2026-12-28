"""The sync hook: after-commit only, merged, never able to fail a workflow."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.integrations.clickup import hooks
from gtaf_factory.integrations.clickup.hooks import Dispatcher


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def make(work, clock=None, debounce=3.0) -> Dispatcher:
    d = Dispatcher(work, debounce=debounce, clock=clock or Clock())
    # keep the tests single-threaded: no background thread is started
    d._ensure_thread = lambda: None  # type: ignore[method-assign]
    return d


def test_changes_within_the_debounce_become_one_sync() -> None:
    clock, seen = Clock(), []
    d = make(seen.append, clock)
    wid = uuid.uuid4()
    d.submit(wid)
    clock.now += 1
    d.submit(wid)
    assert d.run_pending() == 0  # still inside the quiet period
    clock.now += 4
    assert d.run_pending() == 1
    assert seen == [wid]
    assert d.idle()


def test_flush_ignores_the_debounce() -> None:
    seen = []
    d = make(seen.append)
    d.submit(uuid.uuid4())
    d.flush(1.0)
    assert len(seen) == 1


def test_a_failing_sync_is_swallowed_and_retried_later_then_given_up() -> None:
    clock, calls = Clock(), []

    def work(wid):
        calls.append(wid)
        raise RuntimeError("ClickUp is down")

    d = make(work, clock)
    d.submit(uuid.uuid4())
    for _ in range(hooks.MAX_ATTEMPTS + 2):
        clock.now += hooks.RETRY_SECONDS + 5
        d.run_pending()  # must never raise
    assert len(calls) == hooks.MAX_ATTEMPTS
    assert d.idle()


def test_a_new_change_resets_the_retry_count() -> None:
    clock, calls = Clock(), []

    def work(wid):
        calls.append(wid)
        raise RuntimeError("down")

    d = make(work, clock)
    wid = uuid.uuid4()
    for _ in range(3):
        d.submit(wid)
        clock.now += 100
        d.run_pending()
    assert len(calls) >= 3


def session(new=(), dirty=()) -> SimpleNamespace:
    return SimpleNamespace(new=list(new), dirty=list(dirty), info={})


def row(table: str, workflow_id) -> SimpleNamespace:
    return SimpleNamespace(__tablename__=table, workflow_id=workflow_id)


def test_only_workflow_rows_are_collected(monkeypatch: pytest.MonkeyPatch) -> None:
    wid, other = uuid.uuid4(), uuid.uuid4()
    s = session(
        new=[row("approvals", wid), row("clickup_links", other), row("repo_connections", other)],
        dirty=[row("workflows", wid), row("artefacts", wid)],
    )
    hooks._collect(s, None)
    assert s.info[hooks.PENDING_KEY] == {wid}


def test_nothing_is_queued_before_the_commit_and_a_rollback_forgets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queued: list = []
    monkeypatch.setattr(hooks, "_get_dispatcher", lambda: SimpleNamespace(submit=queued.append))
    wid = uuid.uuid4()
    s = session(new=[row("approvals", wid)])
    hooks._collect(s, None)
    assert queued == []
    hooks._forget(s)
    hooks._queue(s)
    assert queued == []
    hooks._collect(s, None)
    hooks._queue(s)
    assert queued == [wid]


def test_install_does_nothing_when_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hooks, "_installed", False)
    # the test run sets the kill switch, so this is the "disabled" path
    assert hooks.disabled_by_environment()
    assert hooks.install_if_enabled(object()) is False


def test_install_is_off_without_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hooks, "_installed", False)
    monkeypatch.delenv(hooks.ENV_KILL_SWITCH)
    monkeypatch.setattr(hooks, "load_settings", lambda: SimpleNamespace(enabled=False))
    assert hooks.install_if_enabled(object()) is False


def test_a_broken_setting_does_not_stop_start_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hooks, "_installed", False)
    monkeypatch.delenv(hooks.ENV_KILL_SWITCH)

    def boom():
        raise ValueError("bad folder id")

    monkeypatch.setattr(hooks, "load_settings", boom)
    assert hooks.install_if_enabled(object()) is False


def test_install_attaches_three_listeners_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hooks, "_installed", False)
    monkeypatch.delenv(hooks.ENV_KILL_SWITCH)
    monkeypatch.setattr(hooks, "load_settings", lambda: SimpleNamespace(enabled=True))
    attached: list[str] = []
    targets: list = []

    def listen(target, name, fn):
        targets.append(target)
        attached.append(name)

    monkeypatch.setattr(hooks.event, "listen", listen)
    assert hooks.install_if_enabled(object()) is True
    assert hooks.install_if_enabled(object()) is False
    assert attached == ["after_flush", "after_commit", "after_rollback"]
    assert targets == [Session, Session, Session]  # every session, not one sessionmaker
    monkeypatch.setattr(hooks, "_installed", False)


def test_a_savepoint_neither_queues_nor_forgets(monkeypatch: pytest.MonkeyPatch) -> None:
    queued: list = []
    monkeypatch.setattr(hooks, "_get_dispatcher", lambda: SimpleNamespace(submit=queued.append))
    wid = uuid.uuid4()
    s = session(new=[row("workflows", wid)])
    s.in_nested_transaction = lambda: True
    hooks._collect(s, None)
    hooks._queue(s)
    hooks._forget(s)
    assert queued == []
    s.in_nested_transaction = lambda: False
    hooks._queue(s)
    assert queued == [wid]
