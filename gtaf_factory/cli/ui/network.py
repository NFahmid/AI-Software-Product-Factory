"""Showing that the workflow is paused because the network is down.

``gtaf_factory.factory_common.network`` tells its listeners when the connection is lost, at every check while it
is still down, and when it is back (or when the wait was given up). The CLI turns each into one
line, in the same place as every other message, so a person sees "paused: waiting for the network"
and then "continuing" instead of a failure. Colour: yellow while paused, green when it resumes, red
if the wait is given up; ``--plain`` output has no colour and the same words.
"""

from __future__ import annotations

from collections.abc import Callable

from rich.console import Console

from gtaf_factory.factory_common.network import NetworkEvent, add_listener, describe_wait

_STYLE = {"lost": "warn", "waiting": "muted", "restored": "ok", "gave_up": "err"}


def show_network_events(console: Console) -> Callable[[], None]:
    """Print every network event on ``console``. Returns a function that stops doing so."""

    def show(event: NetworkEvent) -> None:
        # markup off: the text names things (a git command, a check) that may contain brackets.
        console.print(describe_wait(event), style=_STYLE[event.kind], markup=False)

    return add_listener(show)
