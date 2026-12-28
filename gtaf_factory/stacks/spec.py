"""What a tech stack needs from the sandbox, as data.

* A **toolchain** (``sandbox/toolchains/<name>.yaml``) is one language toolchain: how to recognise
  its commands, which executables it runs, what its install step is, which files its tools litter
  the workspace with, which registries it fetches from.
* A **bundle** (``sandbox/bundles/<id>/bundle.yaml``) is one sandbox image: the toolchains it
  carries, and where its Dockerfile and build script are. A repository's checks, baseline tests and
  coding agent all run in one bundle's image.

Everything is validated strictly (``extra="forbid"``, bounded sizes, safe names and paths): these
files are reviewed by a person, but they are also what an LLM drafts for a stack the factory has not
seen, and they widen what the sandbox policy lets run, so the loader never trusts their shape.
"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

NAME_RE = r"^[a-z][a-z0-9-]{0,39}$"
#: ``name:tag``, the same shape ``gtaf_factory.validation_engine.config`` accepts for a config's ``image:``.
IMAGE_RE = r"^[a-z0-9][a-z0-9._/-]{0,100}:[A-Za-z0-9][A-Za-z0-9._-]{0,60}$"
#: An image a toolchain layer copies from. It may name a version placeholder
#: (``node:{{node}}-slim``): the toolchain's ``versions`` say what it becomes, and the result
#: must be an ``IMAGE_RE`` image.
IMAGE_TEMPLATE_RE = r"^[a-z0-9{][a-z0-9._/{}-]{0,100}:[A-Za-z0-9{][A-Za-z0-9._{}-]{0,60}$"
#: ``{{pin}}`` in a layer: the version chosen for that pin (see ``VersionSpec``).
PLACEHOLDER_RE = re.compile(r"\{\{([a-z][a-z0-9-]{0,39})\}\}")
_EXECUTABLE_RE = re.compile(r"^[a-z0-9][a-z0-9._+-]{0,39}$")
_HOST_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_FILE_NAME_RE = re.compile(r"^\.?[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_LANGUAGE_RE = re.compile(r"^[A-Z][A-Za-z0-9+#.\- ]{0,30}$")
_REL_PATH_RE = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+){0,4}$")

Name = Annotated[str, Field(pattern=NAME_RE)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


def _unique(values: list[str], what: str) -> list[str]:
    if len(set(values)) != len(values):
        raise ValueError(f"{what} has duplicates")
    return values


_INSTALL_COMMAND_RE = r"^[A-Za-z0-9{}._ =/@:+,\[\]-]+$"


class InstallVariant(_Strict):
    """An install command for a folder that has ``file`` (e.g. ``requirements.txt``), or for a
    project whose package manager is ``manager`` (``pnpm``, ``poetry``; the stack detector says
    which). ``{file}`` in the command is the file the detector chose to install from, relative
    to the project's folder (``requirements/dev.txt``); ``{tool}`` the toolchain tool."""

    file: str | None = None
    manager: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{0,39}$")
    command: str = Field(min_length=3, max_length=200, pattern=_INSTALL_COMMAND_RE)
    #: The install when the project has no committed lock file (``pnpm install`` instead of
    #: ``pnpm install --frozen-lockfile``).
    command_without_lockfile: str | None = Field(
        default=None, min_length=3, max_length=200, pattern=_INSTALL_COMMAND_RE
    )
    #: Commands run after ``command``, in order, in the same folder and with the same network
    #: (``pip install --user -e .`` after the requirements).
    then: list[str] = Field(default_factory=list, max_length=4)
    #: Commands run after ``then`` that may fail without stopping anything (``pip install -e .``
    #: for a project that is not a package).
    optional: list[str] = Field(default_factory=list, max_length=4)

    @field_validator("file")
    @classmethod
    def _file(cls, value: str | None) -> str | None:
        if value is not None and not _FILE_NAME_RE.fullmatch(value):
            raise ValueError("file must be a bare file name")
        return value

    @field_validator("then", "optional")
    @classmethod
    def _then(cls, value: list[str]) -> list[str]:
        for command in value:
            if not re.fullmatch(_INSTALL_COMMAND_RE, command) or len(command) > 200:
                raise ValueError(f"invalid install command {command!r}")
        return value

    @model_validator(mode="after")
    def _selects(self) -> InstallVariant:
        if self.file is None and self.manager is None:
            raise ValueError("an install variant needs a file or a manager to select it")
        return self


class InstallSpec(_Strict):
    """The dependency install: the one step of a stack that may reach the network (through the
    install proxy), so that every other check, the baseline tests and the agent run offline."""

    #: ``{tool}`` is replaced by the toolchain tool the repository's commands use.
    command: str = Field(min_length=3, max_length=200, pattern=r"^[A-Za-z0-9{}._ =/@:+-]+$")
    #: A committed lock file; with it, ``lockfile_flag`` is appended so the install can never
    #: rewrite it behind the agent's back.
    lockfile: str | None = None
    lockfile_flag: str | None = Field(default=None, pattern=r"^--?[a-z][a-z0-9-]*$")
    #: The install when the repository has no committed lock file, for a tool whose lock-enforcing
    #: command (``npm ci``) fails without one. Omitted: ``command`` is used either way.
    command_without_lockfile: str | None = Field(
        default=None, min_length=3, max_length=200, pattern=r"^[A-Za-z0-9{}._ =/@:+-]+$"
    )
    timeout_seconds: int = Field(default=600, ge=30, le=1800)
    #: Install commands chosen by the files of the folder, first match wins. Set: a folder with
    #: none of the files gets no install step (there is nothing to install from).
    by_file: list[InstallVariant] = Field(default_factory=list, max_length=8)
    #: Install commands chosen by the project's package manager (the stack detector says which),
    #: before ``by_file``. A variant whose ``manager`` is set and ``file`` is not.
    by_manager: list[InstallVariant] = Field(default_factory=list, max_length=12)
    #: Run once for each file the stack detector chose to install from (``{file}``, relative to
    #: the project's folder), in its order: ``requirements/base.txt`` then ``requirements/dev.txt``.
    per_file: str | None = Field(
        default=None, min_length=3, max_length=200, pattern=_INSTALL_COMMAND_RE
    )
    #: The install exits non-zero for a reason that is not about the packages (a Gradle build
    #: whose tests fail runs them for real to fetch the test runtime): it is not required and
    #: does not stop the checks after it; those checks give the verdict.
    tolerate_failure: bool = False

    @field_validator("lockfile")
    @classmethod
    def _lockfile(cls, value: str | None) -> str | None:
        if value is not None and not _FILE_NAME_RE.fullmatch(value):
            raise ValueError("lockfile must be a bare file name")
        return value


class Adaptation(_Strict):
    """``<tool> <subcommand> ...`` gets ``add_flag`` (after the subcommand) when it lacks it: the
    install step already fetched the packages, so the command must not try to fetch them again."""

    tool: str
    subcommands: list[str] = Field(min_length=1, max_length=8)
    add_flag: str = Field(pattern=r"^--?[a-z][a-z0-9-]*$")


class RootJunk(_Strict):
    """Files the stack's tools write at the repository root, junk only in a repository that has
    ``marker`` there (``build/`` is real source in some other projects)."""

    marker: str
    #: Names the workspace digest ignores (top-level path components).
    names: list[str] = Field(min_length=1, max_length=16)
    #: Patterns written to ``.git/info/exclude`` (for example ``/build/``).
    exclude_patterns: list[str] = Field(min_length=1, max_length=16)

    @field_validator("marker")
    @classmethod
    def _marker(cls, value: str) -> str:
        if not _FILE_NAME_RE.fullmatch(value):
            raise ValueError("marker must be a bare file name")
        return value

    @field_validator("names")
    @classmethod
    def _names(cls, value: list[str]) -> list[str]:
        for name in value:
            if not _FILE_NAME_RE.fullmatch(name):
                raise ValueError(f"invalid junk name {name!r}")
        return _unique(value, "names")

    @field_validator("exclude_patterns")
    @classmethod
    def _patterns(cls, value: list[str]) -> list[str]:
        for pattern in value:
            if not re.fullmatch(r"/?\.?[A-Za-z0-9][A-Za-z0-9._-]{0,63}/?", pattern):
                raise ValueError(f"invalid exclude pattern {pattern!r}")
        return _unique(value, "exclude_patterns")


_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
#: npm and pnpm read their settings from lower-case ``npm_config_*`` variables.
_NPM_CONFIG_RE = re.compile(r"^npm_config_[a-z][a-z0-9_]{0,40}$")
_ABS_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]{1,120}$")
#: A path inside the image a layer copies from may name a version (``/opt/gradle-{{gradle}}``).
_ABS_SRC_RE = re.compile(r"^/[A-Za-z0-9._/{}-]{1,120}$")
_APT_RE = re.compile(r"^[a-z0-9][a-z0-9.+-]{0,60}$")
MAX_STEP_CHARS = 800


class CopyFrom(_Strict):
    """``COPY --from=<image> <src> <dst>``: a toolchain taken from an official image (``golang``,
    ``rust``, ``eclipse-temurin``) instead of downloaded, so there is no download to trust."""

    image: str = Field(pattern=IMAGE_TEMPLATE_RE)
    src: str = Field(pattern=_ABS_SRC_RE.pattern)
    dst: str = Field(pattern=_ABS_PATH_RE.pattern)


class ImageLayer(_Strict):
    """What a toolchain adds on top of the default sandbox image, as the Dockerfile renderer
    (``gtaf_factory.stacks.render``) turns it into lines. The renderer owns everything else (the base image,
    the unprivileged user, the coding agent, the read-only-root rules), so a drafted layer can
    only add: it cannot change who the container runs as or what starts it."""

    #: Pinned versions as build arguments (``GO_VERSION: 1.23.4``), usable in ``root_steps``.
    args: dict[str, str] = Field(default_factory=dict)
    apt_packages: list[str] = Field(default_factory=list, max_length=40)
    copy_from: list[CopyFrom] = Field(default_factory=list, max_length=8)
    #: Shell lines run as root, one ``RUN`` each, after the packages and copies.
    root_steps: list[str] = Field(default_factory=list, max_length=20)
    env: dict[str, str] = Field(default_factory=dict)
    #: Directories put in front of ``PATH``.
    path: list[str] = Field(default_factory=list, max_length=8)
    #: Lines run as the sandbox user (a warm-up that fetches what a check would otherwise need
    #: the network for).
    user_steps: list[str] = Field(default_factory=list, max_length=10)
    #: Environment set after the warm-up (a cache moved into the workspace, for example).
    final_env: dict[str, str] = Field(default_factory=dict)
    #: Shell lines run as root last, for what needs the finished image.
    post_steps: list[str] = Field(default_factory=list, max_length=10)

    @field_validator("args")
    @classmethod
    def _args(cls, value: dict[str, str]) -> dict[str, str]:
        for name, text in value.items():
            if not _ENV_NAME_RE.fullmatch(name) or not re.fullmatch(
                r"[A-Za-z0-9._+{}-]{1,64}", text
            ):
                raise ValueError(f"invalid build argument {name!r}")
        return value

    @field_validator("env", "final_env")
    @classmethod
    def _env(cls, value: dict[str, str]) -> dict[str, str]:
        for name, text in value.items():
            valid_name = _ENV_NAME_RE.fullmatch(name) or _NPM_CONFIG_RE.fullmatch(name)
            if not valid_name or "\n" in text or len(text) > 300:
                raise ValueError(f"invalid environment variable {name!r}")
        return value

    @field_validator("apt_packages")
    @classmethod
    def _apt(cls, value: list[str]) -> list[str]:
        for name in value:
            if not _APT_RE.fullmatch(name):
                raise ValueError(f"invalid package name {name!r}")
        return _unique(value, "apt_packages")

    @field_validator("path")
    @classmethod
    def _path_dirs(cls, value: list[str]) -> list[str]:
        for directory in value:
            if not _ABS_PATH_RE.fullmatch(directory):
                raise ValueError(f"invalid PATH directory {directory!r}")
        return _unique(value, "path")

    @field_validator("root_steps", "user_steps", "post_steps")
    @classmethod
    def _steps(cls, value: list[str]) -> list[str]:
        for step in value:
            if not step.strip() or "\n" in step or len(step) > MAX_STEP_CHARS:
                raise ValueError("a step is one non-empty line of at most 800 characters")
        return value


class DependencyDir(_Strict):
    """A folder the install step fills with thousands of small files (``node_modules``). The
    sandbox keeps it on a Docker volume instead of the repository's folder: on Windows and macOS
    writing tens of thousands of files into a shared host folder takes many times longer than into
    Docker's own disk (a Next.js install: over 30 minutes against about one)."""

    #: Relative to every project folder that has one of ``markers`` (``node_modules`` next to each
    #: package.json), or to the repository root when it starts with ``/`` (``/.pydeps``).
    name: str
    markers: list[str] = Field(min_length=1, max_length=8)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not _FILE_NAME_RE.fullmatch(value.removeprefix("/")):
            raise ValueError("a folder name, optionally starting with '/'")
        return value

    @field_validator("markers")
    @classmethod
    def _markers(cls, value: list[str]) -> list[str]:
        for name in value:
            if not _FILE_NAME_RE.fullmatch(name):
                raise ValueError(f"invalid marker {name!r}")
        return value


VERSION_RE = re.compile(r"^[0-9]{1,4}(\.[0-9]{1,4}){0,2}$")


class VersionSpec(_Strict):
    """A tool whose version follows the repository (``.nvmrc``, ``.fvmrc``, the Gradle wrapper).

    ``pin`` is the tool's key in the stack detector's version pins (``node``, ``python``,
    ``flutter``, ``gradle``); ``{{pin}}`` in the toolchain's layer is replaced by the chosen
    version. ``allowed`` lists the versions an image may be built with, the default among them; a
    version the repository asks for is matched to one of them by ``match`` (``major``: ``20.11``
    becomes the allowed ``20``). Empty ``allowed``: any version of that shape may be built (the
    Flutter SDK and Gradle are downloaded by version, with the checksum published next to them).
    ``layer``: added on top only when the version is not the default (a different Node or Python
    than the default image has)."""

    pin: str = Field(pattern=r"^[a-z][a-z0-9-]{0,39}$")
    default: str
    allowed: list[str] = Field(default_factory=list, max_length=16)
    match: Literal["major", "minor", "exact"] = "major"
    layer: ImageLayer | None = None

    @field_validator("default")
    @classmethod
    def _default(cls, value: str) -> str:
        if not VERSION_RE.fullmatch(value):
            raise ValueError(f"invalid version {value!r}")
        return value

    @field_validator("allowed")
    @classmethod
    def _allowed(cls, value: list[str]) -> list[str]:
        for version in value:
            if not VERSION_RE.fullmatch(version):
                raise ValueError(f"invalid version {version!r}")
        return _unique(value, "allowed")

    @model_validator(mode="after")
    def _default_allowed(self) -> VersionSpec:
        if self.allowed and self.default not in self.allowed:
            raise ValueError("the default version must be one of the allowed ones")
        return self


class ResourceProfile(_Strict):
    """More than the sandbox's standard limits, for a toolchain that cannot build in them (an
    Android Gradle build). Each value is still capped by the security policy's ceilings."""

    memory: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,4}[mg]$")
    cpus: float | None = Field(default=None, gt=0, le=16)
    pids: int | None = Field(default=None, gt=0, le=8192)
    #: For the install step (downloads plus a first compile).
    install_timeout_seconds: int | None = Field(default=None, ge=60, le=3600)
    #: For every other check.
    check_timeout_seconds: int | None = Field(default=None, ge=60, le=3600)


class ToolchainSpec(_Strict):
    name: Name
    description: str = Field(min_length=1, max_length=300)
    #: Built into the default image (Python, Node): it adds no executables, image or install step.
    builtin: bool = False
    #: Language names as the repository profile reports them (``Dart``, ``Python``).
    languages: list[str] = Field(min_length=1, max_length=8)
    #: Executables that identify this toolchain's commands, most specific first. A repository whose
    #: commands start with one of them uses this toolchain.
    tools: list[str] = Field(default_factory=list, max_length=8)
    #: Wrappers the sandbox image has no need for (``fvm flutter test`` runs as ``flutter test``).
    launchers: list[str] = Field(default_factory=list, max_length=4)
    #: Executables the validation and agent-shell command contexts may run (merged into the
    #: security policy on load; the policy's deny-list still wins).
    executables: list[str] = Field(default_factory=list, max_length=16)
    install: InstallSpec | None = None
    adaptations: list[Adaptation] = Field(default_factory=list, max_length=8)
    #: Directory names, at any depth, that the tools write and that are never part of a change.
    junk_dirs: list[str] = Field(default_factory=list, max_length=16)
    #: File names, at any depth, that the tools write and that are never part of a change
    #: (Android's ``local.properties``, written by the Flutter and Gradle tools).
    junk_files: list[str] = Field(default_factory=list, max_length=16)
    root_junk: list[RootJunk] = Field(default_factory=list, max_length=4)
    #: Folders the install fills that live on Docker volumes, not in the workspace's host folder.
    dependency_dirs: list[DependencyDir] = Field(default_factory=list, max_length=4)
    #: Package registries the install step fetches from (the egress allow-list must list them).
    registries: list[str] = Field(default_factory=list, max_length=8)
    #: Commands that prove the image has the tool (``go version``): run once the image is built,
    #: before anything of the repository is. Empty: ``<first tool> --version``.
    smoke: list[str] = Field(default_factory=list, max_length=6)
    #: How the image gets this toolchain; None for a built-in one and for a stack whose image a
    #: person maintains by hand (``BundleSpec.source: handwritten``).
    layer: ImageLayer | None = None
    #: Tools whose version the repository chooses (see ``VersionSpec``).
    versions: list[VersionSpec] = Field(default_factory=list, max_length=4)
    #: A command written with a project's own launcher script is run with the image's tool of the
    #: same version instead (``./gradlew test`` runs ``gradle test``): the repository's wrapper
    #: would download and run code the sandbox never vetted. Keys are the first word as written.
    aliases: dict[str, str] = Field(default_factory=dict)
    #: Flags every command of a tool gets in a check with no network (``gradle`` -> ``--offline``).
    offline_flags: dict[str, str] = Field(default_factory=dict)
    resources: ResourceProfile | None = None

    @field_validator("aliases")
    @classmethod
    def _aliases(cls, value: dict[str, str]) -> dict[str, str]:
        for written, tool in value.items():
            if not re.fullmatch(r"(\./)?[a-z0-9][a-z0-9._-]{0,39}", written):
                raise ValueError(f"invalid alias {written!r}")
            if not _EXECUTABLE_RE.fullmatch(tool):
                raise ValueError(f"alias {written!r} must name a bare executable")
        return value

    @field_validator("offline_flags")
    @classmethod
    def _offline(cls, value: dict[str, str]) -> dict[str, str]:
        for tool, flag in value.items():
            if not _EXECUTABLE_RE.fullmatch(tool) or not re.fullmatch(r"--?[a-z][a-z0-9-]*", flag):
                raise ValueError(f"invalid offline flag {tool!r}: {flag!r}")
        return value

    @field_validator("versions")
    @classmethod
    def _versions(cls, value: list[VersionSpec]) -> list[VersionSpec]:
        _unique([v.pin for v in value], "versions")
        return value

    def version_spec(self, pin: str) -> VersionSpec | None:
        return next((v for v in self.versions if v.pin == pin), None)

    @field_validator("languages")
    @classmethod
    def _languages(cls, value: list[str]) -> list[str]:
        for language in value:
            if not _LANGUAGE_RE.fullmatch(language):
                raise ValueError(f"invalid language name {language!r}")
        return _unique(value, "languages")

    @field_validator("tools", "launchers", "executables")
    @classmethod
    def _executables(cls, value: list[str]) -> list[str]:
        for name in value:
            if not _EXECUTABLE_RE.fullmatch(name):
                raise ValueError(f"invalid executable name {name!r}: a bare lowercase name")
        return _unique(value, "executables")

    @field_validator("smoke")
    @classmethod
    def _smoke(cls, value: list[str]) -> list[str]:
        for command in value:
            if not re.fullmatch(r"[a-z][A-Za-z0-9 ._=/:@-]{0,99}", command):
                raise ValueError(f"invalid smoke command {command!r}")
        return _unique(value, "smoke")

    @field_validator("junk_dirs", "junk_files")
    @classmethod
    def _junk(cls, value: list[str]) -> list[str]:
        for name in value:
            if not _FILE_NAME_RE.fullmatch(name):
                raise ValueError(f"invalid junk name {name!r}")
        return _unique(value, "junk names")

    @field_validator("registries")
    @classmethod
    def _hosts(cls, value: list[str]) -> list[str]:
        for host in value:
            if not _HOST_RE.fullmatch(host):
                raise ValueError(f"invalid registry host {host!r}")
        return _unique(value, "registries")

    @model_validator(mode="after")
    def _coherent(self) -> ToolchainSpec:
        for spec in self.versions:
            if self.builtin and spec.layer is None and len(spec.allowed) > 1:
                raise ValueError(
                    f"versions.{spec.pin}: a builtin toolchain needs a layer for the versions "
                    "that are not the default image's"
                )
        if self.builtin:
            # Its tools are in the default image and allowed by the policy already; it may still
            # say how a project's dependencies are installed and where from.
            if self.executables or self.layer:
                raise ValueError("a builtin toolchain adds no executables or layer")
            if self.registries and self.install is None:
                raise ValueError("registries need an install step that uses them")
            return self
        if not self.tools:
            raise ValueError("a toolchain needs tools: the commands that identify it")
        if set(self.tools) - set(self.executables):
            raise ValueError("every tool must also be an allowed executable")
        for adaptation in self.adaptations:
            if adaptation.tool not in self.tools:
                raise ValueError(f"adaptation for {adaptation.tool!r}, which is not a tool")
        for command in self.smoke:
            if command.split()[0] not in self.tools:
                raise ValueError(f"smoke command {command!r} does not run one of the tools")
        return self


class BundleSpec(_Strict):
    id: Name
    #: The image this bundle builds, ``name:tag`` (the runner only starts images whose name starts
    #: with a registered bundle's, see ``Registry.image_prefixes``).
    image: str = Field(pattern=IMAGE_RE)
    toolchains: list[Name] = Field(min_length=1, max_length=8)
    #: The default image: described here, built from ``sandbox/Dockerfile``.
    builtin: bool = False
    #: Paths relative to ``sandbox/`` (no ``..``): the Dockerfile and the script that builds it.
    dockerfile: str
    build_script: str | None = None
    #: ``handwritten``: a person maintains the Dockerfile. ``rendered``: generated from the
    #: toolchains by the stack agent and reviewed before it was written.
    source: Literal["handwritten", "rendered"] = "handwritten"
    #: The version of each versioned tool this image is built with (pin -> version, see
    #: ``VersionSpec``). A pin not named here is built at its default.
    versions: dict[str, str] = Field(default_factory=dict)

    @field_validator("versions")
    @classmethod
    def _bundle_versions(cls, value: dict[str, str]) -> dict[str, str]:
        for pin, version in value.items():
            if not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", pin) or not VERSION_RE.fullmatch(version):
                raise ValueError(f"invalid version {pin}={version!r}")
        return value

    @field_validator("dockerfile", "build_script")
    @classmethod
    def _path(cls, value: str | None) -> str | None:
        if value is not None and (".." in value.split("/") or not _REL_PATH_RE.fullmatch(value)):
            raise ValueError("a path relative to sandbox/ with no '..' and no unusual characters")
        return value

    @field_validator("toolchains")
    @classmethod
    def _toolchains(cls, value: list[str]) -> list[str]:
        return _unique(value, "toolchains")

    @property
    def image_name(self) -> str:
        return self.image.split(":", 1)[0]

    @property
    def prefix(self) -> str:
        """What a starting image must begin with to be this bundle's: ``name:``."""
        return f"{self.image_name}:"


def smoke_commands(spec: ToolchainSpec) -> list[str]:
    """The commands that prove ``spec``'s tools are in the image."""
    if spec.smoke:
        return list(spec.smoke)
    return [f"{spec.tools[0]} --version"] if spec.tools else []
