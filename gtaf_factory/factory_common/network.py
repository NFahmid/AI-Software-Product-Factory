"""Waiting for the network to come back, instead of failing a long job because it went away.

A workflow runs for many minutes and touches the network all the time: the language model, GitLab,
the package registries. When the computer's connection drops for a moment (Wi-Fi changes, a VPN
reconnects, the laptop wakes up), every call made during that moment fails, and a retry a few
seconds later fails too. Without this module the failure ends the workflow even though nothing is
wrong with it and the connection is back a minute later.

What it does: after a call fails in a way that can be caused by the network, the caller asks
``wait_if_offline``. It checks whether the machine can reach the internet at all (a TCP connection
to a few well-known hosts). If it can, it returns ``False`` at once and the caller's own error
handling goes on as before: a rejected request or a bug is not a network problem. If it cannot, it
**waits**, checking again after 2 s, 4 s, 8 s, ... up to a cap (the backoff grows but is bounded),
and returns ``True`` as soon as a check succeeds, so the caller repeats the same call. The failed
attempt is not counted against the caller's retry budget: the network was at fault, not the work.

The process stays alive and keeps its place; nothing is written to the workflow's state. Listeners
(the terminal front end) are told when the connection is lost, at every wait, and when it is back,
so a person sees "paused: waiting for the network" instead of a failure.

Standard library only: every layer of the factory may use it. Time, sleeping and the connection
check are injectable so tests never wait or open a socket.
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from gtaf_factory.factory_common.redaction import get_logger

logger = get_logger(__name__)

#: Hosts whose reachability stands for "the internet works". Names, not addresses: a broken name
#: server is the usual symptom of a network that just changed, so it must count as offline.
DEFAULT_PROBES: tuple[tuple[str, int], ...] = (("openrouter.ai", 443), ("gitlab.com", 443))

EventKind = Literal["lost", "waiting", "restored", "gave_up"]


@dataclass(frozen=True)
class NetworkEvent:
    """What happened while waiting, for whoever shows it to a person."""

    kind: EventKind
    #: What was being done when the network failed ("GitLab request", "language model call").
    reason: str
    #: How many checks have been made since the connection was lost (0 for ``lost``).
    attempt: int = 0
    #: Seconds since the connection was lost.
    waited_seconds: float = 0.0
    #: Seconds until the next check (only for ``waiting``).
    next_check_seconds: float | None = None


Listener = Callable[[NetworkEvent], None]
Connect = Callable[[str, int, float], bool]

_listeners: list[Listener] = []
_listeners_lock = threading.Lock()


def add_listener(listener: Listener) -> Callable[[], None]:
    """Be told about every network event. Returns a function that removes the listener."""
    with _listeners_lock:
        _listeners.append(listener)

    def remove() -> None:
        with _listeners_lock:
            if listener in _listeners:
                _listeners.remove(listener)

    return remove


def _emit(event: NetworkEvent) -> None:
    with _listeners_lock:
        listeners = list(_listeners)
    for listener in listeners:
        try:
            listener(event)
        except Exception:  # noqa: BLE001 - showing an event must never change what happens next
            logger.debug("a network listener failed", exc_info=True)


def tcp_connect(host: str, port: int, timeout: float) -> bool:
    """True when a TCP connection to ``host:port`` opens (name lookup included)."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class NetworkMonitor:
    """Knows whether the machine is online and waits for it to be, with a growing backoff."""

    def __init__(
        self,
        probes: Sequence[tuple[str, int]] = DEFAULT_PROBES,
        *,
        enabled: bool = True,
        base_delay: float = 2.0,
        factor: float = 2.0,
        max_delay: float = 60.0,
        max_total: float = 0.0,
        probe_timeout: float = 3.0,
        connect: Connect | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.probes = tuple(probes)
        self.enabled = enabled and bool(self.probes)
        self._base_delay = base_delay
        self._factor = factor
        self._max_delay = max_delay
        #: Seconds to keep waiting before giving up; 0 means wait for as long as it takes.
        self._max_total = max_total
        self._probe_timeout = probe_timeout
        # None: ``tcp_connect``, looked up when it is used so a test can replace it for everything.
        self._connect = connect
        self._sleep = sleep
        self._clock = clock

    def is_online(self) -> bool:
        """True when any probe host can be reached. One reachable host is enough: a single
        service being down is not the network being down."""
        connect = self._connect or tcp_connect
        return any(connect(host, port, self._probe_timeout) for host, port in self.probes)

    def delay(self, attempt: int) -> float:
        """Seconds to wait before check number ``attempt`` (1-based): 2, 4, 8, ... capped."""
        return min(self._base_delay * self._factor ** (attempt - 1), self._max_delay)

    def wait_if_offline(self, reason: str) -> bool:
        """After a network-looking failure: wait for the network and say whether to try again.

        ``False``: do not try again for the network's sake. The machine is online (so the failure
        was something else), waiting is switched off, or the wait ran out (``max_total``).
        ``True``: the machine was offline and is online now; repeat the call. It blocks (and
        sleeps) in between, and a ``KeyboardInterrupt`` ends the wait like any other.
        """
        if not self.enabled or self.is_online():
            return False
        started = self._clock()
        logger.warning("network lost during %s; waiting for it to come back", reason)
        _emit(NetworkEvent("lost", reason))
        attempt = 0
        while True:
            attempt += 1
            delay = self.delay(attempt)
            waited = self._clock() - started
            if self._max_total and waited + delay > self._max_total:
                delay = max(0.0, self._max_total - waited)
            _emit(NetworkEvent("waiting", reason, attempt, waited, delay))
            self._sleep(delay)
            waited = self._clock() - started
            if self.is_online():
                logger.warning("network is back after %.0fs; continuing", waited)
                _emit(NetworkEvent("restored", reason, attempt, waited))
                return True
            if self._max_total and waited >= self._max_total:
                logger.error("network still down after %.0fs; giving up the wait", waited)
                _emit(NetworkEvent("gave_up", reason, attempt, waited))
                return False


_monitor: NetworkMonitor | None = None
_monitor_lock = threading.Lock()


def get_monitor() -> NetworkMonitor:
    """The process-wide monitor (created with the defaults the first time it is asked for)."""
    global _monitor
    with _monitor_lock:
        if _monitor is None:
            _monitor = NetworkMonitor()
        return _monitor


def set_monitor(monitor: NetworkMonitor | None) -> None:
    """Install the monitor built from the application's settings (``None``: back to defaults)."""
    global _monitor
    with _monitor_lock:
        _monitor = monitor


def wait_if_offline(reason: str) -> bool:
    """``NetworkMonitor.wait_if_offline`` on the process-wide monitor."""
    return get_monitor().wait_if_offline(reason)


def describe_wait(event: NetworkEvent) -> str:
    """One plain line for an event, shared by every front end."""
    if event.kind == "lost":
        return f"Network lost during {event.reason}. Paused: waiting for the connection."
    if event.kind == "waiting":
        return (
            f"Still offline ({_duration(event.waited_seconds)}). "
            f"Checking again in {_duration(event.next_check_seconds or 0)}."
        )
    if event.kind == "restored":
        return f"Network is back after {_duration(event.waited_seconds)}. Continuing."
    return f"Network still down after {_duration(event.waited_seconds)}. Stopped waiting."


def _duration(seconds: float) -> str:
    total = int(round(seconds))
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"
