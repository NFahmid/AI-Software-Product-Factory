"""Stack manifest: the tech stack of a target repository, read from its manifest files.

Produced by ``gtaf_factory.agents.stack.detect.detect_stack`` without a language model and without running
anything from the repository. The manifest is later shown to a language model, so every field is
**closed**: an enumeration, a fixed vocabulary id, a version number, a hostname, a command built
from a fixed template, or a path made only of safe characters. A manifest value never carries free
text from the repository (a ``package.json`` ``description``, a README line, a source comment). The
constraints below are checked again when the model is built, so a bug in the detector cannot let
such text through.

Unknown fields are a contract violation (same strictness as ``schemas/repo_profile.py``).
"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

Role = Literal["frontend", "backend", "library", "unknown"]
Language = Literal[
    "javascript",
    "typescript",
    "python",
    "go",
    "rust",
    "java",
    "kotlin",
    "csharp",
    "ruby",
    "php",
    "elixir",
    "dart",
]

#: One path segment: letters, digits and ``._@+-`` only, so a name cannot hold a sentence.
SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9._@+-]{1,64}$")
MAX_PATH_SEGMENTS = 12
MAX_COMPONENTS = 60
MAX_EVIDENCE_PATHS = 24
MAX_WARNINGS = 40


def _relative_path(value: str, *, allow_root: bool) -> str:
    if value == ".":
        if allow_root:
            return value
        raise ValueError("expected a file path, not the repository root")
    segments = value.split("/")
    if len(segments) > MAX_PATH_SEGMENTS:
        raise ValueError("path is nested too deeply")
    for segment in segments:
        if segment in {".", ".."} or not SAFE_SEGMENT.match(segment):
            raise ValueError("path holds a segment with unsafe characters")
    return value


def _directory(value: str) -> str:
    return _relative_path(value, allow_root=True)


def _file(value: str) -> str:
    return _relative_path(value, allow_root=False)


DirectoryPath = Annotated[str, AfterValidator(_directory)]
FilePath = Annotated[str, AfterValidator(_file)]
Identifier = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")]
Version = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,31}$")]
#: A shell command built from a fixed template: no quotes, pipes, ``;``, ``&``, ``$`` or backticks.
Command = Annotated[str, StringConstraints(pattern=r"^[a-z.][A-Za-z0-9 ./_:=@-]{0,119}$")]
Hostname = Annotated[
    str,
    StringConstraints(
        pattern=r"^[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?)+$"
    ),
]
Warning_ = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9 ./_:@+,()=-]{1,200}$")]
EnvName = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")]
EnvValue = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:/@+=,-]{0,120}$")]


class StackComponent(BaseModel):
    """One buildable part of the repository (a frontend, a backend, a library) in one directory."""

    model_config = ConfigDict(extra="forbid")

    path: DirectoryPath = Field(
        description="Directory of the component, relative to the repo root."
    )
    role: Role = "unknown"
    language: Language
    framework: Identifier | None = None
    toolchain: Identifier = Field(
        description="Stable toolchain id, for example node or java-gradle."
    )
    version_pins: dict[Identifier, Version] = Field(default_factory=dict, max_length=8)
    version_pin_sources: dict[Identifier, FilePath] = Field(
        default_factory=dict,
        max_length=8,
        description="The file each pin in version_pins came from.",
    )
    package_manager: Identifier
    lockfile: FilePath | None = None
    install_command: Command | None = None
    #: Files the install reads, relative to the repository root (``backend/requirements/dev.txt``),
    #: the most complete first. Empty: the toolchain's own rule decides.
    install_files: list[FilePath] = Field(default_factory=list, max_length=6)
    #: Set for a member of a workspace (npm/pnpm/yarn workspaces, melos, a Gradle build): the
    #: folder whose install fills this one's dependencies too.
    install_root: DirectoryPath | None = None
    #: Generated code the project does not commit and its checks need first (``prisma generate``,
    #: ``dart run build_runner build``), run after the install with no network.
    prepare_commands: list[Command] = Field(default_factory=list, max_length=4)
    lint_command: Command | None = None
    typecheck_command: Command | None = None
    test_command: Command | None = None
    #: Environment the checks need that the repository does not commit (Django's settings module,
    #: a placeholder for each variable its ``.env.example`` names). Values are generated, never
    #: copied from the repository, except a settings module path, which is a dotted identifier.
    env: dict[EnvName, EnvValue] = Field(default_factory=dict, max_length=40)
    registries: list[Hostname] = Field(default_factory=list, max_length=12)
    needs_device_sdk: bool = Field(
        default=False,
        description=(
            "True when building or running the component needs an emulator or a platform SDK "
            "(Android, Xcode) that the sandbox lacks."
        ),
    )
    #: True when the project's requirements include packages that are built from source on
    #: install (``psycopg2``, ``mysqlclient``): the image then needs a compiler and client libraries.
    native_build: bool = False
    #: Backing services the project's tests or settings name (``postgres``, ``mysql``,
    #: ``redis``). The sandbox runs the checks with placeholders in their place unless it can start
    #: the service.
    services: list[Identifier] = Field(default_factory=list, max_length=6)
    evidence_paths: list[FilePath] = Field(default_factory=list, max_length=MAX_EVIDENCE_PATHS)

    @model_validator(mode="after")
    def _pins_have_sources(self) -> StackComponent:
        if set(self.version_pin_sources) != set(self.version_pins):
            raise ValueError("version_pin_sources must name a file for exactly the pinned tools")
        return self


class StackManifest(BaseModel):
    """Everything the repository needs to be built, as found by the detector."""

    model_config = ConfigDict(extra="forbid")

    components: list[StackComponent] = Field(default_factory=list, max_length=MAX_COMPONENTS)
    toolchains: list[Identifier] = Field(
        default_factory=list, description="Sorted, unique toolchain ids of all components."
    )
    warnings: list[Warning_] = Field(default_factory=list, max_length=MAX_WARNINGS)

    @model_validator(mode="after")
    def _toolchains_match_components(self) -> StackManifest:
        if self.toolchains != sorted({c.toolchain for c in self.components}):
            raise ValueError("toolchains must be the sorted unique toolchains of the components")
        return self


__all__ = [
    "EnvName",
    "EnvValue",
    "SAFE_SEGMENT",
    "Language",
    "Role",
    "StackComponent",
    "StackManifest",
]
