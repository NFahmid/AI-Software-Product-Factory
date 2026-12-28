"""Detect the tech stack of a checked-out repository, without a language model.

``detect_stack(root)`` walks the repository, reads the manifest files it knows (``package.json``,
``pyproject.toml``, ``go.mod``, ``Cargo.toml``, ``pom.xml``, ``build.gradle``, ``*.csproj``,
``Gemfile``, ``composer.json``, ``mix.exs``, ``pubspec.yaml``...) and returns a ``StackManifest``.

Safety, because the manifest is later shown to a language model:

* Nothing from the repository is executed. Files are only read and parsed (JSON, TOML, YAML with
  safe loaders; Gradle, Maven, Ruby and Elixir files are searched for a fixed vocabulary only).
* Nothing free-form is copied out. A component holds ids from a fixed vocabulary, version numbers,
  commands from templates and file names made of safe characters. Package names, descriptions,
  READMEs and source text never reach the manifest (``gtaf_factory.schemas.stack`` enforces this again).
* Symbolic links and junctions are not followed, and the walk is bounded in depth and entries.
"""

from __future__ import annotations

import os
from pathlib import Path

from gtaf_factory.agents.stack.ecosystems import DETECTORS, dotnet_solution_fallback
from gtaf_factory.agents.stack.files import DirContext, Scan
from gtaf_factory.schemas.stack import (
    MAX_COMPONENTS,
    MAX_EVIDENCE_PATHS,
    SAFE_SEGMENT,
    StackComponent,
    StackManifest,
)

MAX_DEPTH = 6
MAX_ENTRIES = 20_000

#: Directories of dependencies, build output or tool state: never the project's own manifests.
SKIP_DIRS = frozenset(
    {
        "node_modules",
        "build",
        "dist",
        "out",
        "vendor",
        "target",
        "venv",
        "virtualenv",
        "site-packages",
        "__pycache__",
        "bower_components",
        "coverage",
        "pods",
        "deriveddata",
    }
)
#: Toolchains whose multi-module projects list their members in a root manifest.
_AGGREGATING = frozenset({"java-gradle", "java-maven", "rust"})


class _Budget:
    def __init__(self, entries: int) -> None:
        self.entries = entries
        self.exhausted = False
        self.unusual_names = 0


def detect_stack(root: Path) -> StackManifest:
    """The components, toolchains and warnings of the repository checked out at ``root``."""
    root = Path(root).resolve()
    scan = Scan(root=root)
    components: list[StackComponent] = []
    if not root.is_dir():
        scan.warn("repository root is not a directory")
        return _manifest([], scan)

    budget = _Budget(MAX_ENTRIES)
    _walk(root, ".", 0, scan, components, budget)
    if not any(c.toolchain == "dotnet" for c in components):
        components += dotnet_solution_fallback(scan.solution_dirs)
    if budget.exhausted:
        scan.warn("entry limit reached: detection may be incomplete")
    if budget.unusual_names:
        scan.warn(f"skipped {budget.unusual_names} paths with unusual names")

    components = _merge_members(components, scan)
    components = _release_flutter_android(components, scan)
    components.sort(key=lambda c: (c.path, c.toolchain))
    if len(components) > MAX_COMPONENTS:
        scan.warn(f"component limit reached: kept {MAX_COMPONENTS} of {len(components)}")
        components = components[:MAX_COMPONENTS]
    if not components:
        scan.warn("no recognised manifest found")
    return _manifest(components, scan)


def _manifest(components: list[StackComponent], scan: Scan) -> StackManifest:
    # Rebuilt from plain data so every constraint of the schema is checked on the final result.
    return StackManifest.model_validate(
        {
            "components": [c.model_dump() for c in components],
            "toolchains": sorted({c.toolchain for c in components}),
            "warnings": scan.warnings,
        }
    )


def _is_link(entry: os.DirEntry[str]) -> bool:
    return entry.is_symlink() or (hasattr(entry, "is_junction") and entry.is_junction())


def _walk(
    directory: Path,
    rel: str,
    depth: int,
    scan: Scan,
    components: list[StackComponent],
    budget: _Budget,
) -> None:
    files: set[str] = set()
    subdirs: list[str] = []
    try:
        with os.scandir(directory) as iterator:
            entries = sorted(iterator, key=lambda e: e.name)
    except OSError:
        return
    for entry in entries:
        budget.entries -= 1
        if budget.entries < 0:
            budget.exhausted = True
            break
        name = entry.name
        try:
            if _is_link(entry):
                continue
            is_dir = entry.is_dir(follow_symlinks=False)
            is_file = entry.is_file(follow_symlinks=False)
        except OSError:
            continue
        if is_dir:
            if name.startswith(".") or name.lower() in SKIP_DIRS:
                continue
            if not SAFE_SEGMENT.match(name):
                budget.unusual_names += 1
                continue
            subdirs.append(name)
        elif is_file:
            if SAFE_SEGMENT.match(name):
                files.add(name)
            else:
                budget.unusual_names += 1
    if "pyvenv.cfg" in files:
        return  # a virtual environment, not a project

    ctx = DirContext(
        scan=scan,
        directory=directory,
        rel=rel,
        files=frozenset(files),
        dirs=frozenset(subdirs),
    )
    for trigger, detector in DETECTORS:
        if not trigger(ctx):
            continue
        try:
            components.extend(detector(ctx))
        except ValueError:
            scan.warn(f"manifest skipped: {rel}")

    if depth >= MAX_DEPTH:
        if subdirs:
            scan.warn(f"depth limit reached below {rel}")
        return
    for name in subdirs:
        if budget.exhausted:
            return
        child_rel = name if rel == "." else f"{rel}/{name}"
        _walk(directory / name, child_rel, depth + 1, scan, components, budget)


def _is_inside(path: str, parent: str) -> bool:
    return parent == "." or path.startswith(parent + "/")


def _merged_test(parent: StackComponent, member: StackComponent) -> str | None:
    """An Android member makes the whole Gradle build an Android one: its unit tests run per
    variant (``testDebugUnitTest``), which the root build only knows once a member says so."""
    if parent.test_command and member.framework == "android" and parent.framework != "android":
        return member.test_command
    return parent.test_command


def _merged_check(parent: StackComponent, member: StackComponent, field: str) -> str | None:
    """A check the root build does not define but an Android member does (``lintDebug``,
    ``assembleDebug``): the root gets it with the member's framework."""
    own = getattr(parent, field)
    if own or member.framework != "android" or parent.framework == "android":
        return own  # type: ignore[no-any-return]
    return getattr(member, field)  # type: ignore[no-any-return]


_JVM_TEST_SUFFIXES = (".kt", ".java")


def _has_jvm_tests(root: Path, rel: str) -> bool:
    folder = root / (rel if rel != "." else "") / "app" / "src" / "test"
    try:
        return folder.is_dir() and any(
            p.suffix in _JVM_TEST_SUFFIXES for p in folder.rglob("*") if p.is_file()
        )
    except OSError:
        return False


def _release_flutter_android(components: list[StackComponent], scan: Scan) -> list[StackComponent]:
    """A Flutter app's ``android/`` folder is built by Flutter, not by Gradle on its own.

    Its build files apply the Flutter Gradle plugin, which needs the Flutter SDK path that
    ``flutter pub get`` writes to ``local.properties``, and a bare ``gradle`` has no wrapper there.
    ``gradle dependencies``, ``lintDebug``, ``test`` and ``assembleDebug`` therefore can never
    pass in the sandbox. The component stays (its toolchain and Android SDK need are real), but
    it drafts no commands, unless the folder has JVM unit tests of its own.
    """
    flutter_roots = {c.path for c in components if c.toolchain == "dart-flutter"}
    result: list[StackComponent] = []
    for component in components:
        parent = component.path.rsplit("/", 1)[0] if "/" in component.path else "."
        owned = (
            component.toolchain == "java-gradle"
            and component.framework == "android"
            and component.path.rsplit("/", 1)[-1] == "android"
            and parent in flutter_roots
            and not _has_jvm_tests(scan.root, component.path)
            and any(
                [
                    component.install_command,
                    component.lint_command,
                    component.test_command,
                    component.typecheck_command,
                ]
            )
        )
        if owned:
            scan.warn(
                f"{component.path}: the Android folder of the Flutter app at {parent} is built "
                "by Flutter, so no Gradle checks are drafted for it (no JVM unit tests)"
            )
            component = component.model_copy(
                update={
                    "install_command": None,
                    "lint_command": None,
                    "test_command": None,
                    "typecheck_command": None,
                }
            )
        result.append(component)
    return result


def _merge_members(components: list[StackComponent], scan: Scan) -> list[StackComponent]:
    """Fold the members of a Gradle, Maven or Cargo multi-module project into its root component.

    The members share the root's toolchain, so keeping them apart would only repeat it. The root
    keeps their evidence files, learns their framework and role if it has none, and needs a device
    SDK if any member does.
    """
    roots = sorted(
        (key for key in scan.aggregators if key[0] in _AGGREGATING), key=lambda key: len(key[1])
    )
    merged: dict[tuple[str, str], StackComponent] = {}
    for component in sorted(components, key=lambda c: len(c.path)):
        key = (component.toolchain, component.path)
        root = next(
            (
                r
                for r in roots
                if r[0] == key[0] and r != key and r in merged and _is_inside(key[1], r[1])
            ),
            None,
        )
        if root is None:
            merged[key] = component
            continue
        parent = merged[root]
        pins = {**component.version_pins, **parent.version_pins}
        sources = {**component.version_pin_sources, **parent.version_pin_sources}
        merged[root] = parent.model_copy(
            update={
                "version_pins": dict(list(pins.items())[:8]),
                "version_pin_sources": {k: sources[k] for k in list(pins)[:8]},
                "framework": parent.framework or component.framework,
                "role": parent.role if parent.role != "unknown" else component.role,
                "needs_device_sdk": parent.needs_device_sdk or component.needs_device_sdk,
                "test_command": _merged_test(parent, component),
                "lint_command": _merged_check(parent, component, "lint_command"),
                "typecheck_command": _merged_check(parent, component, "typecheck_command"),
                "registries": sorted({*parent.registries, *component.registries}),
                "evidence_paths": sorted({*parent.evidence_paths, *component.evidence_paths})[
                    :MAX_EVIDENCE_PATHS
                ],
            }
        )
    return list(merged.values())
