"""A stack proposal as files: build them, show them, check them, write them.

A proposal is a handful of data files under ``sandbox/``: the toolchain files it adds or changes and
one bundle (its ``bundle.yaml`` and the Dockerfile and build script rendered from the toolchains).
Nothing here talks to a model or to Docker.

Writing is the dangerous step, so it is narrow: only paths of the two shapes the registry reads,
never outside ``sandbox/``, never through a symlink, never over an existing file unless the caller
names it (a reviewed revision), and every file is checked as a whole registry first. If the written
files do not load, they are taken back.
"""

from __future__ import annotations

import difflib
import re
import shutil
import tempfile
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml

from gtaf_factory.stacks.registry import Registry, StackRegistryError, load_registry
from gtaf_factory.stacks.render import build_command, render_build_script, render_dockerfile
from gtaf_factory.stacks.spec import BundleSpec, ToolchainSpec
from gtaf_factory.stacks.validate import Finding, check_toolchain

_NAME = r"[a-z][a-z0-9-]{0,39}"
#: The only paths a proposal may contain, relative to ``sandbox/``.
ALLOWED_PATHS: tuple[re.Pattern[str], ...] = (
    re.compile(rf"^toolchains/{_NAME}\.yaml$"),
    re.compile(rf"^bundles/{_NAME}/(bundle\.yaml|Dockerfile|build_image\.sh)$"),
)
MAX_FILES = 24
MAX_FILE_BYTES = 128 * 1024


class ProposalError(ValueError):
    """The proposal cannot be written (a bad path, an overwrite nobody approved, a bad registry)."""


@dataclass(frozen=True, slots=True)
class Change:
    path: str
    status: Literal["new", "modified", "unchanged"]


# ----- building the files -------------------------------------------------------------------


def dump_yaml(spec: ToolchainSpec | BundleSpec) -> str:
    """The canonical YAML of a spec: fields in the model's order, defaults left out."""
    data = spec.model_dump(mode="json", exclude_defaults=True, exclude_none=True)
    return yaml.safe_dump(data, sort_keys=False, default_flow_style=False, width=100)


def build_files(
    bundle: BundleSpec,
    toolchains: Sequence[ToolchainSpec],
    default_image: str,
    *,
    write: Collection[str] | None = None,
) -> dict[str, str]:
    """Every file of a proposal for ``bundle`` (its toolchains, listed in ``toolchains``).

    ``write`` names the toolchains whose YAML is part of the proposal (the new ones); the others
    are only read, to render the Dockerfile, and their files are left as they are. Default: all.
    """
    files = {
        f"toolchains/{spec.name}.yaml": dump_yaml(spec)
        for spec in toolchains
        if write is None or spec.name in write
    }
    base = f"bundles/{bundle.id}"
    files[f"{base}/bundle.yaml"] = dump_yaml(bundle)
    files[f"{base}/Dockerfile"] = render_dockerfile(bundle, list(toolchains), default_image)
    files[f"{base}/build_image.sh"] = render_build_script(bundle)
    return files


# ----- showing them ---------------------------------------------------------------------------


def _read(root: Path, relative: str) -> str | None:
    path = root / relative
    return path.read_text(encoding="utf-8") if path.is_file() else None


def plan_changes(root: Path, files: Mapping[str, str]) -> list[Change]:
    changes = []
    for path in sorted(files):
        current = _read(root, path)
        status: Literal["new", "modified", "unchanged"] = (
            "new" if current is None else "unchanged" if current == files[path] else "modified"
        )
        changes.append(Change(path, status))
    return changes


def render_diff(root: Path, files: Mapping[str, str]) -> str:
    """A unified diff of every file against what ``root`` has (a new file against nothing)."""
    parts = []
    for change in plan_changes(root, files):
        if change.status == "unchanged":
            continue
        before = _read(root, change.path) or ""
        diff = difflib.unified_diff(
            before.splitlines(keepends=True),
            files[change.path].splitlines(keepends=True),
            fromfile="/dev/null" if change.status == "new" else f"a/sandbox/{change.path}",
            tofile=f"b/sandbox/{change.path}",
        )
        parts.append("".join(diff))
    return "\n".join(parts)


def summarize(registry: Registry, bundle: BundleSpec) -> dict[str, list[str]]:
    """What a person approves besides the files: what the proposal widens."""
    specs = [registry.toolchains[name] for name in bundle.toolchains if name in registry.toolchains]
    return {
        "image": [bundle.image],
        "executables": sorted({e for s in specs for e in s.executables}),
        "registries": sorted({h for s in specs for h in s.registries}),
        "languages": sorted({lang for s in specs for lang in s.languages}),
    }


# ----- checking them --------------------------------------------------------------------------


def check_paths(files: Mapping[str, str]) -> None:
    if not files or len(files) > MAX_FILES:
        raise ProposalError(f"a proposal has 1 to {MAX_FILES} files, not {len(files)}")
    for path, text in files.items():
        if not any(pattern.fullmatch(path) for pattern in ALLOWED_PATHS):
            raise ProposalError(f"{path!r} is not a path a proposal may write")
        if len(text.encode("utf-8")) > MAX_FILE_BYTES:
            raise ProposalError(f"{path!r} is larger than {MAX_FILE_BYTES} bytes")


def _overlay(root: Path, files: Mapping[str, str], into: Path) -> None:
    """A scratch copy of the registry data of ``root`` with ``files`` laid over it."""
    for name in ("toolchains", "bundles"):
        if (root / name).is_dir():
            shutil.copytree(root / name, into / name, symlinks=False)
    # Files the existing bundles point at (the default image's, a hand-written bundle's).
    try:
        current = load_registry(root)
    except StackRegistryError as exc:
        raise ProposalError(f"the registry as it is cannot be loaded: {exc}") from None
    for bundle in current.bundles.values():
        for relative in filter(None, (bundle.dockerfile, bundle.build_script)):
            target = into / relative
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(root / relative, target)
    for relative, text in files.items():
        target = into / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")


def check_proposal(root: Path, files: Mapping[str, str]) -> tuple[Registry, list[Finding]]:
    """Load the registry as it would be with ``files`` written, without writing anything.

    Raises ``ProposalError`` when it would not load (a bad file, a generated Dockerfile that is not
    what its toolchains render to, a tool two toolchains claim); otherwise returns that registry
    and every finding (warnings for the reviewer; errors already made it refuse to load).
    """
    check_paths(files)
    with tempfile.TemporaryDirectory(prefix="stack-proposal-") as scratch:
        _overlay(root, files, Path(scratch))
        try:
            registry = load_registry(Path(scratch))
        except StackRegistryError as exc:
            raise ProposalError(str(exc).replace(scratch, "sandbox")) from None
    findings = [f for spec in registry.toolchains.values() for f in check_toolchain(spec)]
    return registry, findings


# ----- writing them ---------------------------------------------------------------------------


def apply_files(
    root: Path, files: Mapping[str, str], *, overwrite: frozenset[str] = frozenset()
) -> list[Change]:
    """Write ``files`` under ``root`` (``sandbox/``) and return what changed.

    An existing file that differs is replaced only when its path is in ``overwrite`` (a revision a
    person approved). After writing, the registry is loaded for real; if it does not load, every
    file written is put back and ``ProposalError`` is raised.
    """
    check_paths(files)
    check_proposal(root, files)
    changes = plan_changes(root, files)
    for change in changes:
        target = root / change.path
        if change.status == "modified" and change.path not in overwrite:
            raise ProposalError(f"{change.path} already exists and differs; it was not approved")
        for parent in [target, *target.parents]:
            if parent == root:
                break
            if parent.is_symlink():
                raise ProposalError(f"{change.path} goes through a symlink")
    written: list[tuple[Path, str | None]] = []
    try:
        for change in changes:
            if change.status == "unchanged":
                continue
            target = root / change.path
            written.append((target, _read(root, change.path)))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(files[change.path], encoding="utf-8", newline="\n")
        load_registry(root)
    except Exception as exc:
        for target, before in reversed(written):
            if before is None:
                target.unlink(missing_ok=True)
            else:
                target.write_text(before, encoding="utf-8", newline="\n")
        for target, before in written:
            if before is None:
                _remove_empty_parents(target.parent, root)
        raise ProposalError(f"the files were taken back: {exc}") from exc
    return changes


def _remove_empty_parents(directory: Path, root: Path) -> None:
    while directory != root and directory.is_dir() and not any(directory.iterdir()):
        directory.rmdir()
        directory = directory.parent


# ----- telling the user -----------------------------------------------------------------------


def next_steps_text(bundle: BundleSpec, changes: Sequence[Change], hosts: Sequence[str]) -> str:
    """What the user does next, in order: build, then share the change. Printed, never run."""
    paths = [f"sandbox/{c.path}" for c in changes if c.status != "unchanged"]
    lines = [
        f"A new tech stack was encountered ({', '.join(bundle.toolchains)}) and the sandbox was "
        f"extended to support it. {len(paths)} file(s) were written in this repository:",
        *[f"  {p}" for p in paths],
        "",
        "1. Build the image (this can take several minutes and needs the network):",
        f"     {build_command(bundle)}",
    ]
    if hosts:
        lines += [
            "2. The install step fetches packages through the egress proxy. Make sure its",
            "   allow-list has these hosts (PREVIEW_EGRESS_ALLOWLIST in .env), then restart it:",
            f"     {','.join(hosts)}",
            "     docker compose -f sandbox/proxy/docker-compose.sandbox-proxy.yml up -d",
        ]
    step = 3 if hosts else 2
    lines += [
        f"{step}. Update the remote so others get the same sandbox: push a branch or open a PR/MR:",
        f"     git switch -c stack/{bundle.id}",
        f"     git add {' '.join(paths)}",
        f'     git commit -m "feat(sandbox): add the {bundle.id} stack"',
        f"     git push -u <remote> stack/{bundle.id}",
        "The factory does not commit or push for you. It will verify the image once it is built.",
    ]
    return "\n".join(lines)
