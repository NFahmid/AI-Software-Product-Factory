"""``ENVIRONMENT_AUTO_SETUP``: the working environment of a repository is set up without asking.

When it is on, the factory takes the environment decisions itself (approve the CI check list it
generated, build a missing sandbox image, approve, build and verify a stack it drafted) and records
each as made by ``AUTO_ACTOR``. The hard rules stay: drafted toolchains still pass every safety
check before they are written, and checks still run in the sandbox with no network.
"""

from __future__ import annotations

from typing import Any

#: Who a decision taken by ``ENVIRONMENT_AUTO_SETUP`` is recorded as.
AUTO_ACTOR = "auto:environment-setup"


def auto_setup(ctx: Any) -> bool:
    """Is the working environment set up without asking?"""
    return bool(getattr(ctx.settings, "environment_auto_setup", False))


def auto_actor(ctx: Any) -> str:
    """The name an automatic decision is recorded under (and for whom it was taken)."""
    return f"{AUTO_ACTOR} (for {ctx.actor.actor_id})"


__all__ = ["AUTO_ACTOR", "auto_actor", "auto_setup"]
