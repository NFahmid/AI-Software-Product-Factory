"""Backends by name: adding one is a module plus one ``register_backend`` line."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from gtaf_factory.device_testing.backend import DeviceTestBackend

BackendFactory = Callable[..., DeviceTestBackend]

_FACTORIES: dict[str, BackendFactory] = {}


class UnknownBackend(KeyError):
    pass


def register_backend(name: str, factory: BackendFactory) -> None:
    _FACTORIES[name] = factory


def available_backends() -> list[str]:
    return sorted(_FACTORIES)


def create_backend(name: str, **options: Any) -> DeviceTestBackend:
    try:
        factory = _FACTORIES[name]
    except KeyError:
        raise UnknownBackend(
            f"unknown device-test backend {name!r} (known: {', '.join(available_backends())})"
        ) from None
    return factory(**options)
