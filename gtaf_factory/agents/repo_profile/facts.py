"""Facts about a checked-out repository, read from its files with no language model.

Builds on the Engineering Agent's read-only repository loader (allowlisted instruction files,
marker files, a file tree, a denylist for ``.env*``/keys/credentials, redaction of every loaded
text) and adds the few extra things a profile needs: the build/test/lint commands the repository
itself declares and which CI configuration it has. Nothing here executes repository code or leaves
the workspace; symlinks that point outside it are skipped.
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

import yaml

from gtaf_factory.agents.engineer.context.budget import ContextBudget
from gtaf_factory.agents.engineer.context.models import RepositoryContext
from gtaf_factory.agents.engineer.context.repo_loader import is_denied_name, load_repository_context
from gtaf_factory.agents.engineer.context.strategy import DEFAULT_INSTRUCTION_FILES, ContextStrategy
from gtaf_factory.agents.environment.aggregates import covered_by_parent
from gtaf_factory.agents.repo_profile.code_map import (
    KeySource,
    declared_validation_commands,
    find_lockfiles,
    find_manifests,
    key_sources,
    outline,
    source_files,
)
from gtaf_factory.agents.repo_profile.grounding import collect_grounding
from gtaf_factory.agents.repo_profile.style import collect_style_facts
from gtaf_factory.agents.stack.detect import detect_stack
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.schemas.repo_profile import (
    MAX_LAYOUT_ENTRIES,
    CommandHint,
    GroundingFacts,
    OutlineEntry,
    ProfileFacts,
)
from gtaf_factory.schemas.stack import StackManifest
from gtaf_factory.stacks import get_registry

logger = get_logger(__name__)

#: Languages the sandbox images can build and test: what the stack registry's toolchains declare
#: (``sandbox/toolchains/*.yaml``): Python and Node in the default image, Dart / Flutter in its own.
SANDBOX_LANGUAGES = get_registry().languages()  # at import; profiling asks the registry again

#: README first (what the project is), then the documents that say how it is built.
PROFILE_INSTRUCTION_FILES: tuple[str, ...] = (
    *DEFAULT_INSTRUCTION_FILES,
    "ARCHITECTURE.md",
    "docs/architecture.md",
    "docs/README.md",
)
PROFILE_STRATEGY = ContextStrategy(
    name="repo-profile-v1", instruction_files=PROFILE_INSTRUCTION_FILES
)
PROFILE_BUDGET = {
    "repo_instructions_max_chars": 24_000,
    "repo_instruction_file_max_chars": 8_000,
    "file_tree_max_chars": 8_000,
    "file_tree_max_entries": 300,
    "file_tree_max_depth": 3,
}

_MAX_MANIFEST_BYTES = 256_000
_CI_FILES = (".gitlab-ci.yml", "Jenkinsfile", "azure-pipelines.yml", ".circleci/config.yml")
_SCRIPT_KINDS: dict[str, str] = {
    "test": "test",
    "lint": "lint",
    "build": "build",
    "format": "format",
    "fmt": "format",
    "typecheck": "typecheck",
    "type-check": "typecheck",
    "start": "run",
    "dev": "run",
}
_MAKE_TARGET = re.compile(r"^([A-Za-z0-9_.-]+)\s*:(?!=)", re.MULTILINE)
# Languages whose toolchain has one conventional test/build command, used when nothing is declared.
_CONVENTIONAL: dict[str, tuple[tuple[str, str], ...]] = {
    "go.mod": (("test", "go test ./..."), ("build", "go build ./...")),
    "Cargo.toml": (("test", "cargo test"), ("build", "cargo build")),
    "pom.xml": (("test", "mvn test"), ("build", "mvn package")),
}


def dart_commands(root: Path) -> list[tuple[str, str]]:
    """The checks a Dart or Flutter project has by convention: analysis and its tests.

    ``flutter analyze`` fails on infos and warnings by default, which an established app usually
    has by the dozen, so the check blocks only on errors: the one thing a change must never add.
    """
    text = _safe_read(root, "pubspec.yaml")
    if text is None:
        return []
    try:
        pubspec = yaml.safe_load(text)
    except yaml.YAMLError:
        return []
    if not isinstance(pubspec, dict):
        return []
    dependencies = pubspec.get("dependencies")
    flutter = isinstance(dependencies, dict) and isinstance(dependencies.get("flutter"), dict)
    tests = root / "test"
    has_tests = tests.is_dir() and any(tests.rglob("*_test.dart"))
    tool = "flutter" if flutter else "dart"
    commands = [("lint", f"{tool} analyze --no-fatal-infos --no-fatal-warnings")]
    if has_tests:
        commands.append(("test", f"{tool} test"))
    return commands


@dataclass(frozen=True, slots=True)
class CollectedFacts:
    """The deterministic facts plus the raw material (docs, tree, key sources) the analysis is
    written from."""

    facts: ProfileFacts
    repository: RepositoryContext
    key_sources: tuple[KeySource, ...] = ()


def collect_facts(workspace: Path) -> CollectedFacts:
    root = workspace.resolve()
    repository = load_repository_context(
        root, budget=ContextBudget(**PROFILE_BUDGET), strategy=PROFILE_STRATEGY
    )
    commands = _commands(root, repository.marker_files)
    layout = repository.file_tree[:MAX_LAYOUT_ENTRIES]
    ci_config = _ci_config(root)
    sources = source_files(root)
    entries, omitted = outline(root, sources)
    stack = _stack(root)
    languages = list(repository.metadata.languages)
    for language in stack_languages(stack):
        if language not in languages:
            languages.append(language)
    declared = declared_validation_commands(root, repository.instruction_files, ci_config, commands)
    manifests = find_manifests(root)
    for component in stack.components:
        for path in (*component.evidence_paths, *component.install_files):
            if path not in manifests and len(manifests) < 80:
                manifests.append(path)
    facts = ProfileFacts(
        languages=languages,
        marker_files=list(repository.marker_files),
        instruction_files=[f.path for f in repository.instruction_files],
        ci_config=ci_config,
        commands=commands,
        layout=layout,
        layout_omitted_entries=repository.tree_omitted_entries
        + (len(repository.file_tree) - len(layout)),
        source_outline=entries,
        source_outline_omitted_files=omitted,
        validation_commands=[*declared, *component_commands(root, stack, declared)],
        lockfiles=find_lockfiles(root),
        manifests=manifests,
        stack=stack,
        unsupported_languages=[
            lang for lang in languages if lang not in get_registry().languages()
        ],
        style=collect_style_facts(root),
        grounding=_grounding(root, entries),
    )
    return CollectedFacts(
        facts=facts, repository=repository, key_sources=tuple(key_sources(root, sources))
    )


#: The stack detector's language ids as the profile and the registry name them.
_LANGUAGE_NAMES = {
    "python": "Python",
    "javascript": "JavaScript",
    "typescript": "TypeScript",
    "dart": "Dart",
    "kotlin": "Kotlin",
    "java": "Java",
    "go": "Go",
    "rust": "Rust",
    "csharp": "C#",
    "ruby": "Ruby",
    "php": "PHP",
    "elixir": "Elixir",
}


def _stack(root: Path) -> StackManifest:
    """The stack detector's reading of the whole repository; empty if it fails."""
    try:
        return detect_stack(root)
    except Exception:  # noqa: BLE001 - the profile must still be built
        logger.exception("stack detection failed")
        return StackManifest()


def stack_languages(stack: StackManifest | None) -> list[str]:
    """Languages of every project the detector found, in the profile's spelling."""
    found: list[str] = []
    for component in stack.components if stack is not None else []:
        name = _LANGUAGE_NAMES.get(component.language)
        if name and name not in found:
            found.append(name)
    return found


def component_commands(
    root: Path, stack: StackManifest, declared: list[CommandHint]
) -> list[CommandHint]:
    """The checks the detector derived from each project's own manifest (its lint and test
    scripts, a type check, Django's test runner), for every project folder that the instruction
    files and CI did not give a test command. A workspace member whose root build is tested
    already is left out: the root's command runs it."""
    tested = {h.directory for h in declared if h.kind == "test"}
    hints: list[CommandHint] = []
    for component in stack.components:
        folder = component.path
        if folder in tested:
            continue
        if covered_by_parent(root, folder, tested) is not None:
            continue
        source = component.evidence_paths[0] if component.evidence_paths else "stack detector"
        for kind, command in (
            ("lint", component.lint_command),
            ("typecheck", component.typecheck_command),
            ("test", component.test_command),
        ):
            if not command:
                continue
            if any(h.directory == folder and h.kind == kind for h in declared):
                continue
            # Only the tests block: a lint or type check the repository never declared as a gate
            # is reported, since an established codebase often fails it already.
            hints.append(
                CommandHint(
                    kind=kind,  # type: ignore[arg-type]
                    command=command,
                    source=source,
                    directory=folder,
                    advisory=kind != "test",
                )
            )
    return hints


def _grounding(root: Path, entries: list[OutlineEntry]) -> GroundingFacts:
    """The v5 grounding facts; a failure leaves them empty rather than failing the profile."""
    from gtaf_factory.database.config import settings

    try:
        return collect_grounding(root, entries, samples=settings.profile_data_samples_enabled)
    except Exception:  # noqa: BLE001 - grounding is an addition; the profile must still be built
        logger.exception("grounding facts could not be collected")
        return GroundingFacts()


def _safe_read(root: Path, relative: str) -> str | None:
    """Text of ``relative`` if it is a regular, non-denied file inside ``root``; else ``None``."""
    path = root / relative
    if is_denied_name(path.name):
        return None
    try:
        real = path.resolve()
        real.relative_to(root)
        if not real.is_file() or real.stat().st_size > _MAX_MANIFEST_BYTES:
            return None
        return real.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None


def _ci_config(root: Path) -> list[str]:
    found = [name for name in _CI_FILES if _safe_read(root, name) is not None]
    workflows = root / ".github" / "workflows"
    try:
        found += sorted(
            f".github/workflows/{p.name}"
            for p in workflows.iterdir()
            if p.suffix in {".yml", ".yaml"} and p.is_file()
        )
    except OSError:
        pass
    return found


def _commands(root: Path, marker_files: list[str]) -> list[CommandHint]:
    hints: list[CommandHint] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, command: str, source: str) -> None:
        if (kind, command) not in seen:
            seen.add((kind, command))
            hints.append(CommandHint(kind=kind, command=command, source=source))  # type: ignore[arg-type]

    package = _safe_read(root, "package.json")
    if package is not None:
        try:
            scripts = json.loads(package).get("scripts", {})
        except (json.JSONDecodeError, AttributeError):
            scripts = {}
        if isinstance(scripts, dict):
            for name in scripts:
                kind = _SCRIPT_KINDS.get(str(name))
                if kind:
                    add(kind, "npm test" if name == "test" else f"npm run {name}", "package.json")

    makefile = _safe_read(root, "Makefile")
    if makefile is not None:
        for target in _MAKE_TARGET.findall(makefile):
            kind = _SCRIPT_KINDS.get(target) or ("lint" if target == "check" else None)
            if kind:
                add(kind, f"make {target}", "Makefile")

    pyproject = _safe_read(root, "pyproject.toml")
    if pyproject is not None:
        try:
            tools = tomllib.loads(pyproject).get("tool", {})
        except tomllib.TOMLDecodeError:
            tools = {}
        if isinstance(tools, dict):
            if "pytest" in tools:
                add("test", "pytest", "pyproject.toml")
            if "ruff" in tools:
                add("lint", "ruff check .", "pyproject.toml")
            if "mypy" in tools:
                add("typecheck", "mypy .", "pyproject.toml")

    for kind, command in dart_commands(root):
        add(kind, command, "pubspec.yaml")

    for marker, conventional in _CONVENTIONAL.items():
        if marker in marker_files:
            for kind, command in conventional:
                add(kind, command, marker)
    return hints
