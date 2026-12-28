"""Rewrite the generated files of every ``rendered`` bundle from its toolchains.

The registry refuses a generated Dockerfile that is not exactly what its toolchains render to (so a
hand edit cannot slip in). When the renderer itself improves, every generated file is stale and the
registry says so; this puts them right::

    python -m gtaf_factory.stacks.regenerate            # rewrite, then list what changed
    python -m gtaf_factory.stacks.regenerate --check    # change nothing; exit 1 if anything is stale

It touches only the files of bundles marked ``source: rendered``, and only to the text the renderer
produces from their (validated) toolchain files.
"""

from __future__ import annotations

import sys
from pathlib import Path

from gtaf_factory.stacks.registry import StackFileError, StackRegistryError, load_registry
from gtaf_factory.stacks.render import render_build_script, render_dockerfile
from gtaf_factory.stacks.spec import BundleSpec, ToolchainSpec
from gtaf_factory.stacks.validate import check_toolchain, has_errors
from gtaf_factory.stacks.yamlio import load_mapping


def _stale(root: Path) -> dict[str, str]:
    """``{relative path: rendered text}`` for every generated file that differs from its render.

    Reads the data files directly (not through ``load_registry``, which refuses stale files)."""
    toolchains: dict[str, ToolchainSpec] = {}
    for path in sorted((root / "toolchains").glob("*.yaml")):
        spec = ToolchainSpec.model_validate(load_mapping(path.read_text("utf-8"), source=str(path)))
        if has_errors(check_toolchain(spec)):
            raise StackRegistryError(f"toolchain {spec.name!r} breaks the rules; not regenerating")
        toolchains[spec.name] = spec
    bundles = [
        BundleSpec.model_validate(load_mapping(path.read_text("utf-8"), source=str(path)))
        for path in sorted((root / "bundles").glob("*/bundle.yaml"))
    ]
    default = next((b.image for b in bundles if b.builtin), None)
    stale: dict[str, str] = {}
    for bundle in bundles:
        if bundle.source != "rendered":
            continue
        if default is None:
            raise StackRegistryError("a generated bundle needs a default bundle")
        wanted = {
            bundle.dockerfile: render_dockerfile(
                bundle, [toolchains[n] for n in bundle.toolchains], default
            )
        }
        if bundle.build_script:
            wanted[bundle.build_script] = render_build_script(bundle)
        for relative, text in wanted.items():
            target = root / relative
            if not target.is_file() or target.read_text(encoding="utf-8") != text:
                stale[relative] = text
    return stale


def regenerate(root: Path | None = None, *, check: bool = False) -> list[str]:
    """Rewrite (or, with ``check``, only list) the stale generated files; returns their paths."""
    base = Path(root) if root is not None else load_registry_root()
    stale = _stale(base)
    if not check:
        for relative, text in stale.items():
            (base / relative).write_text(text, encoding="utf-8", newline="\n")
        load_registry(base)  # the result must load
    return sorted(stale)


def load_registry_root() -> Path:
    from gtaf_factory.stacks.registry import SANDBOX_DIR

    return SANDBOX_DIR


def main(argv: list[str]) -> int:
    check = "--check" in argv
    try:
        changed = regenerate(check=check)
    except (StackRegistryError, StackFileError, ValueError) as exc:
        print(f"cannot regenerate: {exc}")
        return 2
    if not changed:
        print("every generated file is up to date")
        return 0
    verb = "stale" if check else "rewrote"
    print(f"{verb}: " + ", ".join(changed))
    return 1 if check else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
