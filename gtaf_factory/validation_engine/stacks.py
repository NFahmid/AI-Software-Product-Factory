"""What a stack other than the default needs to be built and tested in the sandbox.

The default sandbox image carries Python tools and Node. Another stack (Flutter and Dart, so far)
needs its own toolchain in the image, and its dependencies come from a package registry the sandbox
cannot reach while it runs checks. The factory therefore does two things for such a stack:

* it names the **image** that has the toolchain (``image:`` in the repository's validation config),
  and
* it fetches the dependencies **once**, in an ``install`` check with ``network: proxy`` (the install
  proxy allows only the package registries its operator listed), into a cache inside the
  workspace. Every other check, the baseline tests and the coding agent then run with no network,
  reading the packages from that cache (``flutter test --no-pub``).

What a stack is, in those terms, is data: ``sandbox/toolchains/*.yaml`` and
``sandbox/bundles/*/bundle.yaml``, read by the ``stacks`` registry. This module is the facade the
validation engine, the repository profile and the engineering run ask; it holds no stack names of
its own, so a stack added to the registry is picked up without a change here.
"""

from __future__ import annotations

from collections.abc import Iterable

from gtaf_factory.stacks import StackMatch, get_registry

#: Kept for what already imports these names: the Flutter stack's image, registries and install
#: timeout, as the registry has them.
_FLUTTER = get_registry().bundles["dart-flutter"]
_FLUTTER_TOOLCHAIN = get_registry().toolchains["dart-flutter"]
#: Default image of the Flutter stack (``sandbox/bundles/dart-flutter/Dockerfile``, generated); ``FLUTTER_SANDBOX_IMAGE``
#: overrides it in ``EngineeringSettings``.
FLUTTER_IMAGE = _FLUTTER.image
#: The install proxy needs these hosts on its allow-list (``PREVIEW_EGRESS_ALLOWLIST``).
PUB_HOSTS = tuple(_FLUTTER_TOOLCHAIN.registries)
INSTALL_TIMEOUT_SECONDS = (
    _FLUTTER_TOOLCHAIN.install.timeout_seconds if _FLUTTER_TOOLCHAIN.install else 600
)

#: A repository's stack: the toolchain, its image, its install step (``StackMatch``).
DartStack = StackMatch


def stack_for_commands(commands: Iterable[str]) -> StackMatch | None:
    """The registered stack (other than the default image's) that any of ``commands`` runs."""
    return get_registry().match(commands)


#: Dart and Flutter were the first such stack; the old name still works.
dart_stack = stack_for_commands


def lockfile_committed(commands: Iterable[str], layout: Iterable[str]) -> bool:
    """Does the repository of this stack have its lock file committed (it is in ``layout``)?
    Its install then enforces the lock (``--enforce-lockfile``) so it cannot rewrite it."""
    stack = stack_for_commands(commands)
    install = stack.toolchain.install if stack is not None else None
    return bool(install and install.lockfile and install.lockfile in set(layout))


def adapt_command(command: str) -> str:
    """``flutter analyze`` / ``flutter test`` read the packages the install check fetched instead of
    trying to fetch them again (there is no network): ``--no-pub`` says so. Anything else is
    returned as it was written."""
    return get_registry().adapt(command)


__all__ = [
    "FLUTTER_IMAGE",
    "INSTALL_TIMEOUT_SECONDS",
    "PUB_HOSTS",
    "DartStack",
    "StackMatch",
    "adapt_command",
    "dart_stack",
    "lockfile_committed",
    "stack_for_commands",
]
