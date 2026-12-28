"""Does the sandbox already support what a repository needs? And if not, what is the smallest
thing to add?

The input is the detected ``StackManifest`` (``gtaf_factory.agents.stack.detect``: toolchain ids such as
``node``, ``go``, ``dart-flutter``), the output a ``CoveragePlan``:

* ``covered``: an image the registry already has carries every toolchain the repository needs.
  Nothing to do.
* ``compose``: every toolchain exists, but no single image has all of them (a Flutter app with a
  Go backend). A new bundle that combines them is rendered: no language model involved.
* ``draft``: some toolchains are not in the registry. A drafting step (the stack agent) writes
  them; the bundle is composed afterwards.
* ``blocked``: it cannot be done with generated images (a needed toolchain is maintained by hand and
  has no image layer to combine, or a component needs a device SDK the sandbox cannot have).

Python and Node are built into the default image, which every generated image extends, so they never
need adding and never make a bundle necessary.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal

from gtaf_factory.schemas.stack import StackManifest
from gtaf_factory.stacks.registry import Registry
from gtaf_factory.stacks.spec import BundleSpec

Status = Literal["covered", "compose", "draft", "blocked"]
INITIAL_VERSION = "0.1.0"
MAX_BUNDLE_ID = 40


@dataclass(frozen=True, slots=True)
class CoveragePlan:
    status: Status
    #: Non-built-in toolchain ids the repository needs.
    needed: tuple[str, ...]
    #: Of those, the ones the registry does not know (to be drafted).
    missing: tuple[str, ...] = ()
    #: The existing bundle that already covers the repository (status ``covered``).
    bundle: BundleSpec | None = None
    #: The id and image of the bundle to create (status ``compose`` or ``draft``).
    new_bundle_id: str | None = None
    new_image: str | None = None
    #: Components the sandbox cannot fully build or test, and why a plan is blocked.
    notes: tuple[str, ...] = field(default_factory=tuple)
    #: ``{pin: version}`` of the tools not at their default (``gtaf_factory.stacks.versions``).
    versions: dict[str, str] = field(default_factory=dict)

    @property
    def needs_new_files(self) -> bool:
        return self.status in ("compose", "draft")


def bundle_id_for(toolchains: Iterable[str]) -> str:
    """A stable bundle id for a set of toolchains: ``go``, ``dart-flutter-go``; a hash when long."""
    ordered = sorted(set(toolchains))
    joined = "-".join(ordered)
    if len(joined) <= MAX_BUNDLE_ID and re.fullmatch(r"[a-z][a-z0-9-]*", joined):
        return joined
    digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()[:8]
    return f"stack-{digest}"


def plan_coverage(manifest: StackManifest, registry: Registry) -> CoveragePlan:
    from gtaf_factory.stacks.plan import build_plan, find_bundle

    builtin = {n for n, t in registry.toolchains.items() if t.builtin}
    environment = build_plan(manifest, registry)
    missing = tuple(
        sorted(
            {t for t in manifest.toolchains if t not in builtin and t not in registry.toolchains}
        )
    )
    needed = tuple(sorted({*environment.toolchains, *missing}))
    versions = dict(environment.versions)
    notes = tuple(
        f"{c.path}: a {c.language} component that needs a device or platform SDK "
        "(emulator, Android, Xcode); the sandbox can analyse and test it, not build it"
        for c in manifest.components
        if c.needs_device_sdk and not ({"java-gradle-android"} & set(needed))
    )
    if not needed:
        default = next((b for b in registry.bundles.values() if b.builtin), None)
        return CoveragePlan("covered", needed, bundle=default, notes=notes)

    bundle = find_bundle(registry, needed, versions) if not missing else None
    if bundle is not None:
        return CoveragePlan("covered", needed, bundle=bundle, notes=notes, versions=versions)

    def renderable(name: str) -> bool:
        spec = registry.toolchains[name]
        return spec.layer is not None or (spec.builtin and bool(spec.versions))

    unrenderable = tuple(n for n in needed if n in registry.toolchains and not renderable(n))
    if unrenderable:
        return CoveragePlan(
            "blocked",
            needed,
            missing=missing,
            notes=(
                *notes,
                "no single image carries "
                + ", ".join(needed)
                + f"; {', '.join(unrenderable)} is maintained by hand and has no image layer to "
                "combine with the others",
            ),
        )
    from gtaf_factory.stacks.plan import bundle_id_for as planned_id

    bundle_id = planned_id(needed, versions)
    return CoveragePlan(
        "draft" if missing else "compose",
        needed,
        missing=missing,
        new_bundle_id=bundle_id,
        new_image=f"ai-factory-{bundle_id}:{INITIAL_VERSION}",
        notes=notes,
        versions=versions,
    )
