"""The environment plan: everything a repository needs to be installed and checked in the sandbox.

``build_plan`` joins what the stack detector found (``StackManifest``: every project in the
repository, its package manager, the files it installs from, its version pins, generated code and
test environment) with what the registry knows (each toolchain's install recipe and image), and
says, per project folder:

* the install steps (the only ones with network, through the install proxy), in order;
* the preparation steps (generated code the project does not commit), with no network;
* the checks the detector derived from the project's own manifests (lint, type check, tests);
* the environment the checks need;

and, for the whole repository, the one image that carries every toolchain at the versions the
repository asks for: an existing bundle when the registry has one, else the id and image name of
the bundle to compose (``gtaf_factory.stacks.coverage``).

Pure: no files, no Docker, no model.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from gtaf_factory.schemas.stack import StackComponent, StackManifest
from gtaf_factory.stacks.registry import Registry
from gtaf_factory.stacks.spec import BundleSpec, InstallSpec, InstallVariant, ToolchainSpec
from gtaf_factory.stacks.versions import choose, flutter_for_dart, is_exact_source, version_suffix

StepKind = Literal["install", "prepare", "lint", "typecheck", "test"]
#: Toolchains that come with another one for a framework (an Android Gradle build needs the SDK).
COMPANIONS: dict[tuple[str, str], str] = {
    ("java-gradle", "android"): "java-gradle-android",
    # A Python project managed by poetry, uv, pdm or pipenv needs that tool to export its lock.
    ("python", "poetry"): "python-poetry",
    ("python", "uv"): "python-uv",
    ("python", "pdm"): "python-pdm",
    ("python", "pipenv"): "python-pipenv",
}
#: A component that builds packages from source also needs a compiler and client libraries.
NATIVE_BUILD_TOOLCHAINS: dict[str, str] = {"python": "python-native"}
INITIAL_VERSION = "0.1.0"
#: Pins that only ever come from a manifest's ``packageManager`` field: the exact version the
#: project runs on, not a lower bound.
EXACT_PINS = frozenset({"pnpm", "yarn", "bun", "android-platform", "android-build-tools"})


@dataclass(frozen=True, slots=True)
class PlannedStep:
    kind: StepKind
    command: str
    directory: str
    timeout_seconds: int | None = None
    #: A failing install that does not stop the checks (``InstallSpec.tolerate_failure``).
    tolerant: bool = False
    #: The toolchain's resource profile, when it asks for more than the standard limits.
    memory: str | None = None
    cpus: float | None = None
    pids: int | None = None

    @property
    def network(self) -> str:
        return "proxy" if self.kind == "install" else "none"


@dataclass(frozen=True, slots=True)
class PlannedComponent:
    path: str
    toolchain: str
    language: str
    framework: str | None
    manager: str
    install: tuple[PlannedStep, ...] = ()
    prepare: tuple[PlannedStep, ...] = ()
    checks: tuple[PlannedStep, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class EnvironmentPlan:
    components: tuple[PlannedComponent, ...]
    #: Toolchains the image must carry beyond the default image (sorted).
    toolchains: tuple[str, ...]
    #: ``{pin: version}`` of every versioned tool that is not at its default.
    versions: Mapping[str, str]
    #: The registered image that carries all of it, or None when one has to be composed.
    bundle: BundleSpec | None
    bundle_id: str
    image: str
    registries: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def exists(self) -> bool:
        return self.bundle is not None

    def component_at(self, directory: str) -> PlannedComponent | None:
        """The project ``directory`` belongs to: itself, else its nearest parent project."""
        best: PlannedComponent | None = None
        for component in self.components:
            path = component.path
            if directory == path or path == "." or directory.startswith(path + "/"):
                if best is None or len(path) > len(best.path):
                    best = component
        return best

    def env_for(self, directory: str) -> dict[str, str]:
        component = self.component_at(directory)
        return dict(component.env) if component is not None else {}

    def install_steps(self) -> list[PlannedStep]:
        return [s for c in self.components for s in (*c.install, *c.prepare)]


def _join(directory: str, name: str) -> str:
    return name if directory == "." else f"{directory}/{name}"


def _relative(path: str, directory: str) -> str:
    return path if directory == "." else path.removeprefix(directory + "/")


def _manager_name(component: StackComponent) -> str:
    """The package manager as the toolchain's install recipe names it: yarn 2 and later (berry)
    installs and locks differently from yarn 1 and is told apart by its pinned version."""
    manager = component.package_manager
    if manager == "gradle" and component.framework == "android":
        return "gradle-android"
    pin = component.version_pins.get("yarn")
    if manager == "yarn" and pin and pin.split(".")[0].isdigit() and int(pin.split(".")[0]) >= 2:
        return "yarn-berry"
    return manager


def _limits(spec: ToolchainSpec | None) -> dict[str, Any]:
    """``memory`` / ``cpus`` / ``pids`` of a toolchain's resource profile (only those it sets)."""
    profile = spec.resources if spec else None
    if profile is None:
        return {}
    wanted = {"memory": profile.memory, "cpus": profile.cpus, "pids": profile.pids}
    return {key: value for key, value in wanted.items() if value is not None}


def _companions(component: StackComponent) -> list[str]:
    """Toolchains that come with ``component``'s own: its framework's, its package manager's, and
    the build tools for packages compiled on install."""
    found = [
        COMPANIONS.get((component.toolchain, component.framework or "")),
        COMPANIONS.get((component.toolchain, component.package_manager)),
        NATIVE_BUILD_TOOLCHAINS.get(component.toolchain) if component.native_build else None,
    ]
    return [name for name in found if name]


def _install_for(
    component: StackComponent, spec: ToolchainSpec, directory: str
) -> list[PlannedStep]:
    """The install steps of ``component`` (run in ``directory``) by the toolchain's recipe."""
    install: InstallSpec | None = spec.install
    if install is None:
        return []
    tool = spec.tools[0] if spec.tools else ""
    timeout = install.timeout_seconds
    if spec.resources and spec.resources.install_timeout_seconds:
        timeout = spec.resources.install_timeout_seconds
    tolerant = install.tolerate_failure

    def step(command: str, *, optional: bool = False) -> PlannedStep:
        return PlannedStep(
            "install",
            command.replace("{tool}", tool),
            directory,
            timeout,
            tolerant=tolerant or optional,
            **_limits(spec),
        )

    def steps_of(variant: InstallVariant, text: str, file: str = "") -> list[PlannedStep]:
        return [
            step(text.replace("{file}", file)),
            *(step(t.replace("{file}", file)) for t in variant.then),
            *(step(t.replace("{file}", file), optional=True) for t in variant.optional),
        ]

    locked = (
        component.lockfile is not None
        and (component.lockfile.rpartition("/")[0] or ".") == directory
    )
    manager = _manager_name(component)
    variant = next((v for v in install.by_manager if v.manager == manager), None)
    if variant is not None:
        text = variant.command
        if not locked and variant.command_without_lockfile:
            text = variant.command_without_lockfile
        return steps_of(variant, text)
    if install.per_file and component.install_files:
        return [
            step(install.per_file.replace("{file}", _relative(path, component.path)))
            for path in component.install_files
        ]
    if install.by_file:
        names = {_relative(p, component.path) for p in component.evidence_paths}
        chosen = next((v for v in install.by_file if v.file and v.file in names), None)
        if chosen is None:
            return []
        return steps_of(chosen, chosen.command, chosen.file or "")
    text = install.command
    if not locked and install.command_without_lockfile:
        text = install.command_without_lockfile
    if locked and install.lockfile_flag:
        text = f"{text} {install.lockfile_flag}"
    return [step(text)]


def _checks(component: StackComponent, spec: ToolchainSpec | None) -> list[PlannedStep]:
    timeout = spec.resources.check_timeout_seconds if spec and spec.resources else None
    found: list[PlannedStep] = []
    for kind, command in (
        ("lint", component.lint_command),
        ("typecheck", component.typecheck_command),
        ("test", component.test_command),
    ):
        if command:
            found.append(
                PlannedStep(kind, command, component.path, timeout, **_limits(spec))  # type: ignore[arg-type]
            )
    return found


def _versions(
    components: Iterable[StackComponent], registry: Registry, toolchains: Iterable[str]
) -> dict[str, str]:
    """The version of each versioned tool, from every project's pins: the newest one any project
    needs when two disagree (one image serves them all)."""
    specs = [registry.toolchains[n] for n in toolchains if n in registry.toolchains]
    chosen: dict[str, str] = {}
    for spec in specs:
        for version in spec.versions:
            candidates = [
                choose(
                    version,
                    c.version_pins.get(version.pin),
                    exact=version.pin in EXACT_PINS
                    or is_exact_source(c.version_pin_sources.get(version.pin)),
                )
                for c in components
                if version.pin in c.version_pins
            ]
            if version.pin == "flutter":
                # A pubspec with a Dart constraint and no Flutter version: the Flutter that has it.
                candidates += [
                    release
                    for c in components
                    if "flutter" not in c.version_pins and "dart" in c.version_pins
                    if (release := flutter_for_dart(c.version_pins["dart"], version.default))
                ]
            candidates = candidates or [version.default]
            value = max(candidates, key=lambda v: tuple(int(p) for p in v.split(".")))
            if value != version.default:
                chosen[version.pin] = value
    return chosen


def bundle_id_for(toolchains: Iterable[str], versions: Mapping[str, str]) -> str:
    """``node-npm``, ``dart-flutter-node-npm``, ``node-npm-python3-11``; a hash when too long."""
    from gtaf_factory.stacks.coverage import bundle_id_for as base_id

    names = sorted(set(toolchains))
    suffix = version_suffix(versions)
    joined = "-".join([*names, suffix] if suffix else names)
    return base_id([joined]) if joined else "default"


def find_bundle(
    registry: Registry, toolchains: Iterable[str], versions: Mapping[str, str]
) -> BundleSpec | None:
    """The registered bundle that carries ``toolchains`` at exactly ``versions`` (smallest first).
    No toolchain and no version beyond the default: the default image."""
    needed = set(toolchains)
    if not needed and not versions:
        return next((b for b in registry.bundles.values() if b.builtin), None)
    candidates = sorted(
        (
            b
            for b in registry.bundles.values()
            if needed <= set(b.toolchains) and dict(b.versions) == dict(versions)
        ),
        key=lambda b: (len(b.toolchains), b.id),
    )
    return candidates[0] if candidates else None


def build_plan(manifest: StackManifest, registry: Registry) -> EnvironmentPlan:
    components = list(manifest.components)
    by_path = {c.path: c for c in components}
    notes: list[str] = []
    planned: list[PlannedComponent] = []
    toolchains: set[str] = set()
    registries: list[str] = []
    for component in components:
        spec = registry.toolchains.get(component.toolchain)
        if spec is None:
            notes.append(f"{component.path}: no toolchain {component.toolchain} in the registry")
        elif not spec.builtin:
            toolchains.add(spec.name)
        for companion in _companions(component):
            if companion in registry.toolchains:
                toolchains.add(companion)
            else:
                notes.append(f"{component.path}: the toolchain {companion} is not in the registry")
        for service in component.services:
            notes.append(
                f"{component.path}: the tests may need {service}; no {service} is started in the "
                "sandbox, so placeholders stand in for it"
            )
        install: list[PlannedStep] = []
        if spec is not None:
            if component.install_root is None:
                install = _install_for(component, spec, component.path)
            elif component.install_root not in by_path:
                # The workspace root has no project of its own: its install is planned here.
                install = _install_for(component, spec, component.install_root)
            registries += [h for h in spec.registries if h not in registries]
        prepare = [
            PlannedStep("prepare", command, component.path, None, **_limits(spec))  # type: ignore[arg-type]
            for command in component.prepare_commands
        ]
        planned.append(
            PlannedComponent(
                path=component.path,
                toolchain=component.toolchain,
                language=component.language,
                framework=component.framework,
                manager=component.package_manager,
                install=tuple(install),
                prepare=tuple(prepare),
                checks=tuple(_checks(component, spec)),
                env=dict(component.env),
            )
        )
    # One install per folder: two workspace members without a root project share one.
    seen: set[tuple[str, str]] = set()
    unique: list[PlannedComponent] = []
    for item in planned:
        steps = []
        for s in item.install:
            if (s.directory, s.command) not in seen:
                seen.add((s.directory, s.command))
                steps.append(s)
        unique.append(_replace(item, install=tuple(steps)))
    every = toolchains | {c.toolchain for c in components if c.toolchain in registry.toolchains}
    versions = _versions(components, registry, every)
    # A built-in toolchain at a version the default image does not have needs an image too.
    for name in every:
        spec = registry.toolchains[name]
        if spec.builtin and any(v.pin in versions for v in spec.versions):
            toolchains.add(name)
    names = tuple(sorted(toolchains))
    bundle = find_bundle(registry, names, versions)
    if bundle is not None:
        bundle_id, image = bundle.id, bundle.image
    else:
        bundle_id = bundle_id_for(names, versions)
        image = f"ai-factory-{bundle_id}:{INITIAL_VERSION}"
    return EnvironmentPlan(
        components=tuple(unique),
        toolchains=names,
        versions=versions,
        bundle=bundle,
        bundle_id=bundle_id,
        image=image,
        registries=tuple(registries),
        notes=tuple(notes),
    )


def _replace(item: PlannedComponent, **changes: object) -> PlannedComponent:
    return replace(item, **changes)  # type: ignore[arg-type]


__all__ = [
    "COMPANIONS",
    "EnvironmentPlan",
    "PlannedComponent",
    "PlannedStep",
    "build_plan",
    "bundle_id_for",
    "find_bundle",
]
