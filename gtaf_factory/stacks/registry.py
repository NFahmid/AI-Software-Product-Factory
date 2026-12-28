"""The stack registry: every toolchain and sandbox image the factory knows, read from data files.

``sandbox/toolchains/*.yaml`` and ``sandbox/bundles/<id>/bundle.yaml`` (see ``gtaf_factory.stacks.spec``). The
rest of the factory asks the registry instead of naming stacks: which languages the sandbox can
build, which images the runner may start, which executables a check may run, which files are junk,
what a repository's install step is. A new stack is therefore new data files, not new code.

Loading is strict and fails closed: one bad file makes ``load_registry`` raise
``StackRegistryError`` naming it, and the callers (the policy loader, the sandbox settings) stop
rather than start with half a registry.
"""

from __future__ import annotations

import shlex
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel, ValidationError

from gtaf_factory.stacks.render import RenderError, render_build_script, render_dockerfile
from gtaf_factory.stacks.spec import BundleSpec, ToolchainSpec
from gtaf_factory.stacks.validate import check_toolchain, has_errors
from gtaf_factory.stacks.yamlio import StackFileError, load_mapping

SANDBOX_DIR = Path(__file__).resolve().parent.parent / "sandbox"
TOOLCHAINS_DIR = "toolchains"
BUNDLES_DIR = "bundles"
BUNDLE_FILE = "bundle.yaml"


class StackRegistryError(ValueError):
    """The registry cannot be loaded; the message names the file and the problem."""


@dataclass(frozen=True, slots=True)
class StackMatch:
    """A repository's commands matched to one toolchain and the bundle (image) that has it."""

    toolchain: ToolchainSpec
    bundle: BundleSpec
    #: The tool the repository's commands use (``flutter`` or ``dart``).
    tool: str
    #: Wrappers any toolchain strips, for adapting a command written with one.
    _launchers: frozenset[str] = field(default_factory=frozenset, repr=False)

    @property
    def image(self) -> str:
        return self.bundle.image

    def install_command(self, *, lockfile: bool) -> str | None:
        """The dependency install. With a committed lock file the lock is enforced, so the install
        can never rewrite it behind the agent's back (a changed lock would end up in the commit);
        without one there is nothing to enforce. ``None``: this toolchain has no install step."""
        return self.install_command_for(lockfile=lockfile, files=None)

    def install_command_for(self, *, lockfile: bool, files: Collection[str] | None) -> str | None:
        """The install for a folder whose files are ``files`` (None: not known). A toolchain that
        picks its install by file (``requirements.txt``) gets none for a folder without them."""
        install = self.toolchain.install
        if install is None:
            return None
        if install.by_file and files is not None:
            variant = next((v for v in install.by_file if v.file and v.file in files), None)
            if variant is None:
                return None
            return variant.command.replace("{tool}", self.tool).replace(
                "{file}", variant.file or ""
            )
        text = install.command
        if not lockfile and install.command_without_lockfile:
            text = install.command_without_lockfile
        command = text.replace("{tool}", self.tool)
        if lockfile and install.lockfile_flag:
            command += f" {install.lockfile_flag}"
        return command

    def install_check(
        self, *, lockfile: bool, files: Collection[str] | None = None
    ) -> dict[str, object] | None:
        """The ``install`` check of a validation config: the only one with network access."""
        install = self.toolchain.install
        command = self.install_command_for(lockfile=lockfile, files=files)
        if install is None or command is None:
            return None
        return {
            "name": "install",
            "command": command,
            "required": True,
            "kind": "install",
            "network": "proxy",
            "timeout_seconds": install.timeout_seconds,
            # Without the packages nothing after it can pass: skip the rest instead of running
            # them for minutes to produce errors about missing packages.
            "stop_on_failure": True,
        }

    def adapt(self, command: str) -> str:
        return adapt_for(self.toolchain, command, self._launchers)


@dataclass(frozen=True, slots=True)
class Registry:
    root: Path
    toolchains: Mapping[str, ToolchainSpec]
    bundles: Mapping[str, BundleSpec]

    # ----- what the sandbox can do ------------------------------------------------------------

    def languages(self) -> frozenset[str]:
        """Languages whose repositories the sandbox can build and test."""
        return frozenset(lang for t in self.toolchains.values() for lang in t.languages)

    def image_prefixes(self) -> tuple[str, ...]:
        """What an image name must start with for the runner to start it: the default image first,
        then every other bundle's, in id order."""
        ordered = sorted(self.bundles.values(), key=lambda b: (not b.builtin, b.id))
        prefixes: list[str] = []
        for bundle in ordered:
            if bundle.prefix not in prefixes:
                prefixes.append(bundle.prefix)
        return tuple(prefixes)

    def executables(self) -> tuple[str, ...]:
        """Executables the registered toolchains add to the validation and agent-shell command
        contexts (the security policy merges them and its deny-list still applies)."""
        seen: list[str] = []
        for name in sorted(self.toolchains):
            for executable in self.toolchains[name].executables:
                if executable not in seen:
                    seen.append(executable)
        return tuple(seen)

    def default_image(self) -> str | None:
        for bundle in self.bundles.values():
            if bundle.builtin:
                return bundle.image
        return None

    # ----- junk files -------------------------------------------------------------------------

    def junk_dirs(self) -> frozenset[str]:
        return frozenset(d for t in self.toolchains.values() for d in t.junk_dirs)

    def junk_files(self) -> frozenset[str]:
        return frozenset(f for t in self.toolchains.values() for f in t.junk_files)

    def root_junk_names(self, repo: Path) -> tuple[str, ...]:
        """Top-level names that are junk in this repository (its stack's marker file is there)."""
        return tuple(
            name
            for t in self._by_name()
            for rj in t.root_junk
            if (repo / rj.marker).is_file()
            for name in rj.names
        )

    def root_junk_patterns(self, repo: Path) -> tuple[str, ...]:
        return tuple(
            pattern
            for t in self._by_name()
            for rj in t.root_junk
            if (repo / rj.marker).is_file()
            for pattern in rj.exclude_patterns
        )

    def _by_name(self) -> list[ToolchainSpec]:
        return [self.toolchains[name] for name in sorted(self.toolchains)]

    # ----- matching a repository's commands -------------------------------------------------------

    def launchers(self) -> frozenset[str]:
        return frozenset(w for t in self.toolchains.values() for w in t.launchers)

    def aliases(self) -> dict[str, str]:
        """``{written first word: tool}`` of every toolchain (``./gradlew`` -> ``gradle``)."""
        return {k: v for t in self._by_name() for k, v in t.aliases.items()}

    def toolchain_of_tool(self, tool: str) -> ToolchainSpec | None:
        return next((t for t in self._by_name() if tool in t.tools), None)

    def offline(self, command: str) -> str:
        """``command`` as a check with no network runs it: a project's launcher script replaced by
        the image's tool (``./gradlew test`` -> ``gradle test``), the tool's offline flag added, and
        the toolchain's adaptations applied. Anything else is returned as it was written."""
        words = _words(command)
        if not words:
            return command
        aliases = self.aliases()
        if words[0] in aliases:
            words = [aliases[words[0]], *words[1:]]
        spec = self.toolchain_of_tool(words[0].lower())
        if spec is None:
            return " ".join(words) if words != _words(command) else command
        flag = spec.offline_flags.get(words[0])
        if flag and flag not in words:
            words = [words[0], flag, *words[1:]]
        return adapt_for(spec, " ".join(words), self.launchers())

    def bundle_for(self, toolchain: str) -> BundleSpec | None:
        """The image that carries ``toolchain``: one made for it alone before a composite one."""
        candidates = sorted(
            (b for b in self.bundles.values() if toolchain in b.toolchains),
            key=lambda b: (len(b.toolchains), b.id),
        )
        return candidates[0] if candidates else None

    def match(self, commands: Iterable[str]) -> StackMatch | None:
        """The toolchain (not a built-in one) any of ``commands`` runs, else ``None``."""
        aliases = self.aliases()
        tools = {aliases.get(w, w) for w in (first_word(c, self.launchers()) for c in commands)}
        for spec in self._by_name():
            if spec.builtin:
                continue
            for tool in spec.tools:
                if tool in tools:
                    bundle = self.bundle_for(spec.name)
                    if bundle is None:
                        continue
                    return StackMatch(spec, bundle, tool, self.launchers())
        return None

    def install_matches(self, commands: Iterable[str]) -> list[StackMatch]:
        """Every toolchain with an install step (built-in ones too: Python installs its
        requirements) whose tools ``commands`` run, in registry order."""
        aliases = self.aliases()
        tools = {aliases.get(w, w) for w in (first_word(c, self.launchers()) for c in commands)}
        found: list[StackMatch] = []
        for spec in self._by_name():
            if spec.install is None:
                continue
            tool = next((t for t in spec.tools if t in tools), None)
            bundle = self.bundle_for(spec.name)
            if tool is not None and bundle is not None:
                found.append(StackMatch(spec, bundle, tool, self.launchers()))
        return found

    def adapt(self, command: str) -> str:
        """``command`` made to read the packages the install step fetched, per the toolchain it
        belongs to; anything else is returned as it was written."""
        launchers = self.launchers()
        word = first_word(command, launchers)
        for spec in self._by_name():
            if word in spec.tools:
                return adapt_for(spec, command, launchers)
        return command


# ----- command helpers ---------------------------------------------------------------------------


def _words(command: str) -> list[str]:
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


def first_word(command: str, launchers: Iterable[str] = ()) -> str:
    """The executable a command runs, lower case, without ``.bat`` / ``.exe``, looking through a
    launcher (``fvm flutter test`` runs ``flutter``)."""
    words = _words(command.strip())
    if not words:
        return ""
    first = words[0]
    if first in set(launchers) and len(words) > 1:
        first = words[1]
    for suffix in (".bat", ".exe"):
        if first.lower().endswith(suffix):
            first = first[: -len(suffix)]
    return first.lower()


def adapt_for(spec: ToolchainSpec, command: str, launchers: Iterable[str] = ()) -> str:
    words = _words(command)
    launchers = set(launchers)
    if len(words) >= 2 and words[0] in launchers and words[1] in spec.tools:
        words = words[1:]  # the image has the pinned SDK on its PATH; there is no launcher
        command = " ".join(words)
    for adaptation in spec.adaptations:
        if (
            len(words) >= 2
            and words[0] == adaptation.tool
            and words[1] in adaptation.subcommands
            and adaptation.add_flag not in words
        ):
            return " ".join([*words[:2], adaptation.add_flag, *words[2:]])
    return command


# ----- loading -----------------------------------------------------------------------------------


def _read(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise StackRegistryError(f"{path}: not a regular file")
    try:
        return load_mapping(path.read_text(encoding="utf-8"), source=str(path))
    except (OSError, UnicodeDecodeError) as exc:
        raise StackRegistryError(f"{path}: cannot be read: {exc}") from None
    except StackFileError as exc:
        raise StackRegistryError(str(exc)) from None


def _validate(model: type[BaseModel], data: dict[str, Any], path: Path) -> Any:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}"
            for e in exc.errors()[:6]
        )
        raise StackRegistryError(f"{path}: {problems}") from None


def load_registry(root: Path | None = None) -> Registry:
    """Read and validate every toolchain and bundle under ``root`` (default: ``sandbox/``)."""
    base = Path(root) if root is not None else SANDBOX_DIR
    toolchains: dict[str, ToolchainSpec] = {}
    bundles: dict[str, BundleSpec] = {}
    for path in sorted((base / TOOLCHAINS_DIR).glob("*.yaml")):
        spec: ToolchainSpec = _validate(ToolchainSpec, _read(path), path)
        if path.stem != spec.name:
            raise StackRegistryError(f"{path}: the file name must be the toolchain name")
        toolchains[spec.name] = spec
    for path in sorted((base / BUNDLES_DIR).glob(f"*/{BUNDLE_FILE}")):
        bundle: BundleSpec = _validate(BundleSpec, _read(path), path)
        if path.parent.name != bundle.id:
            raise StackRegistryError(f"{path}: the directory name must be the bundle id")
        bundles[bundle.id] = bundle
    registry = Registry(base, MappingProxyType(toolchains), MappingProxyType(bundles))
    _check(registry)
    return registry


def _check(registry: Registry) -> None:
    """The cross-file rules: every reference resolves, and nothing is claimed twice."""
    tool_owner: dict[str, str] = {}
    for spec in registry.toolchains.values():
        for tool in spec.tools:
            if tool in tool_owner:
                raise StackRegistryError(
                    f"tool {tool!r} is claimed by toolchains {tool_owner[tool]!r} and {spec.name!r}"
                )
            tool_owner[tool] = spec.name
    for spec in registry.toolchains.values():
        problems = check_toolchain(spec)
        if has_errors(problems):
            raise StackRegistryError(
                f"toolchain {spec.name!r}: " + "; ".join(str(f) for f in problems[:5])
            )
    image_names: dict[str, str] = {}
    builtin_bundles = [b.id for b in registry.bundles.values() if b.builtin]
    if len(builtin_bundles) > 1:
        raise StackRegistryError(f"more than one default bundle: {sorted(builtin_bundles)}")
    for bundle in registry.bundles.values():
        for name in bundle.toolchains:
            if name not in registry.toolchains:
                raise StackRegistryError(
                    f"bundle {bundle.id!r} names the unknown toolchain {name!r}"
                )
        if bundle.image_name in image_names:
            raise StackRegistryError(
                f"bundles {image_names[bundle.image_name]!r} and {bundle.id!r} build the same "
                f"image name {bundle.image_name!r}"
            )
        image_names[bundle.image_name] = bundle.id
        for relative in filter(None, (bundle.dockerfile, bundle.build_script)):
            target = (registry.root / relative).resolve()
            if registry.root.resolve() not in target.parents or not target.is_file():
                raise StackRegistryError(f"bundle {bundle.id!r}: {relative!r} is not a file here")
        if bundle.source == "rendered":
            _check_rendered(registry, bundle)


def _check_rendered(registry: Registry, bundle: BundleSpec) -> None:
    """A generated Dockerfile (and build script) must be exactly what its toolchains render to: a
    hand edit, or a toolchain changed without regenerating, is refused instead of built."""
    default = registry.default_image()
    if default is None:
        raise StackRegistryError(
            f"bundle {bundle.id!r} is generated but there is no default bundle"
        )
    try:
        toolchains = [registry.toolchains[name] for name in bundle.toolchains]
        expected = {bundle.dockerfile: render_dockerfile(bundle, toolchains, default)}
        if bundle.build_script:
            expected[bundle.build_script] = render_build_script(bundle)
    except RenderError as exc:
        raise StackRegistryError(f"bundle {bundle.id!r}: {exc}") from None
    for relative, text in expected.items():
        if (registry.root / relative).read_text(encoding="utf-8") != text:
            raise StackRegistryError(
                f"bundle {bundle.id!r}: {relative} is not what its toolchains render to; change "
                "the toolchain files, or run `python -m gtaf_factory.stacks.regenerate` after a renderer "
                "change; do not edit it by hand"
            )


@lru_cache(maxsize=1)
def get_registry() -> Registry:
    """The shipped registry (``sandbox/``), read once per process."""
    return load_registry()


def reset_registry_cache() -> None:
    get_registry.cache_clear()
