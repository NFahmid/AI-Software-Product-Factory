"""The per-repository check configuration (Pydantic, ``extra="forbid"`` everywhere).

Commands are written as plain strings (``npm run lint``) and parsed into argv with
the policy engine's ``parse_command_string``: shell syntax is refused at load time,
and nothing is ever run through a shell. Whether the executable may run at all is
decided later by the command policy (``validation`` context), not by this file.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from gtaf_factory.policy_engine import parse_command_string
from gtaf_factory.policy_engine.commands import CommandStringError
from gtaf_factory.sandbox.models import MAX_WORKDIR_LENGTH, WORKDIR_SEGMENT_RE
from gtaf_factory.schemas.ci_result import CheckKind
from gtaf_factory.stacks.spec import IMAGE_RE

CHECK_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-]{0,31}")
ENV_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
#: The check kinds that may reach the install proxy (everything else runs with no network).
_NETWORK_KINDS = frozenset({CheckKind.INSTALL, CheckKind.BUILD})
#: The sandbox's own variables and those that change how programs load or reach the network.
RESERVED_ENV = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "SHELL",
        "TMPDIR",
        "LANG",
        "CI",
        "PYTHONUSERBASE",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "NODE_OPTIONS",
        "NODE_PATH",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "BASH_ENV",
        "ENV",
        "IFS",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
        "JAVA_TOOL_OPTIONS",
        "JDK_JAVA_OPTIONS",
        "_JAVA_OPTIONS",
        "NPM_CONFIG_REGISTRY",
        "GIT_DIR",
        "GIT_CONFIG_GLOBAL",
    }
)
DEFAULT_TIMEOUT_SECONDS = 300
# A sanity bound only; the sandbox policy's timeout ceiling is the real limit.
MAX_TIMEOUT_SECONDS = 3600
ROOT_DIRECTORY = "."
# Check names that identify their kind when `kind` is not set.
_KIND_BY_NAME: dict[str, CheckKind] = {
    "install": CheckKind.INSTALL,
    "lint": CheckKind.LINT,
    "test": CheckKind.TEST,
    "tests": CheckKind.TEST,
    "build": CheckKind.BUILD,
}


class _Strict(BaseModel):
    # strict: no coercion, so `timeout_seconds: true` is an error rather than 1.
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class CheckConfig(_Strict):
    """One check: a command run inside the sandbox, in a given directory, with a timeout."""

    name: str
    command: str
    required: bool = True
    timeout_seconds: int = Field(default=DEFAULT_TIMEOUT_SECONDS, gt=0, le=MAX_TIMEOUT_SECONDS)
    # Relative to the repository root, POSIX separators ("." is the root itself).
    working_directory: str = ROOT_DIRECTORY
    # None: inherit the config-level default.
    stop_on_failure: bool | None = None
    # What the check is for (sets the failure category). None: inferred from the name
    # (install, lint, test/tests, build), otherwise "other".
    kind: Literal["install", "lint", "test", "build", "other"] | None = None
    # "none" (default): no network. "proxy": through the install proxy, which reaches only the
    # package registries its operator allowed. Only an install or a build check may ask for it (a
    # build may fetch what the install did not: a font, a native binary); lint and test run with no
    # network at all. The check's memory limit still applies.
    network: Literal["none", "proxy"] = "none"
    # True: this check may run at the same time as the checks right next to it that are also
    # ``parallel: true`` (a lint and a test run only read the workspace). Results keep the config's
    # order. An install check runs first and alone, so it cannot be parallel.
    parallel: bool = False
    # Environment the command needs that the repository does not commit (a Django settings module,
    # placeholders for the variables its .env.example names). Never secrets: the values are
    # written in this file for anyone to read. The sandbox's own variables cannot be replaced.
    env: dict[str, str] = Field(default_factory=dict)
    # More than the sandbox's standard limits, for a check that cannot run in them (an Android Gradle
    # build). Each is still capped by the security policy's ceilings when the check runs; the
    # factory writes these from a toolchain's resource profile.
    memory: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,4}[mg]$")
    cpus: float | None = Field(default=None, gt=0, le=16)
    pids: int | None = Field(default=None, gt=0, le=8192)

    @field_validator("env")
    @classmethod
    def _env(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 40:
            raise ValueError("at most 40 environment variables")
        for name, text in value.items():
            if not ENV_NAME_RE.fullmatch(name) or name in RESERVED_ENV:
                raise ValueError(f"environment variable {name!r} may not be set by a check")
            if len(text) > 200 or "\n" in text or "\x00" in text:
                raise ValueError(f"environment variable {name!r}: one line of at most 200 chars")
        return value

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not CHECK_NAME_RE.fullmatch(value):
            raise ValueError(
                "must be 1-32 characters: letters, digits, '_' or '-', starting with a "
                "letter or digit"
            )
        return value

    @field_validator("command")
    @classmethod
    def _command(cls, value: str) -> str:
        try:
            parse_command_string(value)
        except CommandStringError as exc:
            raise ValueError(f"{exc} (use one simple command per check; no shell syntax)") from None
        return value

    @field_validator("working_directory")
    @classmethod
    def _working_directory(cls, value: str) -> str:
        if value == ROOT_DIRECTORY:
            return value
        segments = value.split("/")
        if (
            len(value) > MAX_WORKDIR_LENGTH
            or not value
            or any(not WORKDIR_SEGMENT_RE.fullmatch(seg) for seg in segments)
        ):
            raise ValueError(
                "must be '.' or a relative POSIX path such as 'packages/web' "
                "(no '..', no leading or trailing '/', no backslashes)"
            )
        return value

    @model_validator(mode="after")
    def _stop_needs_required(self) -> CheckConfig:
        if self.stop_on_failure and not self.required:
            raise ValueError("stop_on_failure needs required: true (an optional check cannot stop)")
        return self

    @model_validator(mode="after")
    def _network_is_for_installs(self) -> CheckConfig:
        if self.network != "none" and self.resolved_kind not in _NETWORK_KINDS:
            raise ValueError(
                "network: proxy is only for an install or build check (kind: install or build); "
                "every other check runs with no network"
            )
        return self

    @model_validator(mode="after")
    def _install_is_not_parallel(self) -> CheckConfig:
        if self.parallel and (self.resolved_kind is CheckKind.INSTALL or self.network != "none"):
            raise ValueError(
                "an install check runs first and alone; parallel: true is for checks that only "
                "read the workspace"
            )
        return self

    @property
    def argv(self) -> list[str]:
        return parse_command_string(self.command)

    @property
    def resolved_kind(self) -> CheckKind:
        if self.kind is not None:
            return CheckKind(self.kind)
        return _KIND_BY_NAME.get(self.name.lower(), CheckKind.OTHER)

    @property
    def workdir(self) -> str | None:
        """The sandbox ``workdir`` for this check (``None``: the repository root)."""
        return None if self.working_directory == ROOT_DIRECTORY else self.working_directory


ROUTE_RE = re.compile(r"/[A-Za-z0-9_\-./\[\]%]*")


class PreviewConfig(_Strict):
    """How to render the project's pages for the visual UI check (optional).

    Two sandbox runs in the preview image: ``install`` with the npm registry only (preview proxy),
    then the server is started with ``start`` and pages are screenshotted with no network at all.
    The server must answer on ``port`` without network access (an app that needs an API at render
    time cannot be previewed; use a page that does not, or leave the preview out).
    """

    #: What is rendered. ``web`` (default): the pages of a web app, started in the preview image
    #: and screenshotted in a browser. ``flutter``: the screens of a Flutter app, drawn by the
    #: project's own widget tests in the repository's image (the config's top-level ``image``), with
    #: no network; ``install``, ``start``, ``port``, ``ready_path``, ``routes``, ``route_params``,
    #: ``env``, ``render_network`` and ``mask`` do not apply to it (see docs/validation-engine.md,
    #: "Flutter preview").
    kind: Literal["web", "flutter"] = "web"
    #: ``flutter``: the folder (relative to the repository) whose widget tests are screenshotted.
    test_dir: str = "test"
    #: ``flutter``: the image to render in. None: the config's own ``image`` (filled in by the
    #: delivery wiring, so a config names its image once).
    image: str | None = Field(default=None, pattern=IMAGE_RE)
    install: str = "npm ci --ignore-scripts --no-audit --no-fund"
    start: str = "npx next dev -p 3000"
    port: int = Field(default=3000, gt=0, le=65535)
    ready_path: str = "/"
    #: Values for dynamic route segments, e.g. {"bookId": "1"}; routes with unknown ones are
    #: skipped.
    route_params: dict[str, str] = Field(default_factory=dict)
    #: Routes always shown as references, besides the ones picked for the change.
    routes: list[str] = Field(default_factory=list)
    #: [width, height] pairs (CSS pixels).
    viewports: list[list[int]] = Field(default_factory=lambda: [[375, 812], [1280, 800]])
    #: Non-secret environment for the server (never a token: the container gets no secrets).
    env: dict[str, str] = Field(default_factory=dict)
    #: "none" (default): pages render with no network at all. "proxy": through the preview proxy,
    #: for an app that loads data from its own API while rendering; the operator adds the API's
    #: host to PREVIEW_EGRESS_ALLOWLIST.
    render_network: Literal["none", "proxy"] = "none"
    install_timeout_seconds: int = Field(default=600, gt=0, le=MAX_TIMEOUT_SECONDS)
    #: Both are capped by the sandbox policy's timeout ceiling (600 s by default).
    capture_timeout_seconds: int = Field(default=600, gt=0, le=MAX_TIMEOUT_SECONDS)
    #: Compare screenshots with a vision model (costs one model call per CI iteration).
    vision: bool = True
    #: Whether a blocking visual finding fails CI (False: reported to the Reviewer only).
    required: bool = True
    #: Before/after screenshots in the review viewer (``gtaf_factory.orchestrator.local_copies.shots``), which
    #: reuse this section's install/start/port/viewports. CSS selectors painted over in them (a
    #: clock, random data), so the same page renders the same pixels twice.
    mask: list[str] = Field(default_factory=list)
    #: The most changed pages captured per iteration; the rest are listed as not captured.
    max_routes: int = Field(default=5, gt=0, le=20)
    #: A short "what changed" text per page from a vision model (one call per iteration; costs
    #: money). Off by default: the viewer then shows only the deterministic facts.
    describe: bool = False

    @field_validator("install", "start")
    @classmethod
    def _command(cls, value: str) -> str:
        try:
            parse_command_string(value)
        except CommandStringError as exc:
            raise ValueError(f"{exc} (one simple command; no shell syntax)") from None
        return value

    @field_validator("env")
    @classmethod
    def _env(cls, value: dict[str, str]) -> dict[str, str]:
        for name in value:
            if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", name):
                raise ValueError(f"env name {name!r} must match ^[A-Z_][A-Z0-9_]*$")
        return value

    @field_validator("test_dir")
    @classmethod
    def _test_dir(cls, value: str) -> str:
        text = value.strip().strip("/")
        if not re.fullmatch(r"[A-Za-z0-9_\-.]+(/[A-Za-z0-9_\-.]+)*", text) or ".." in text.split(
            "/"
        ):
            raise ValueError("a folder inside the repository, such as 'test' or 'app/test'")
        return text

    @field_validator("ready_path")
    @classmethod
    def _path(cls, value: str) -> str:
        if not ROUTE_RE.fullmatch(value):
            raise ValueError("must be a URL path starting with '/'")
        return value

    @field_validator("mask")
    @classmethod
    def _mask(cls, value: list[str]) -> list[str]:
        if len(value) > 20 or any(not item.strip() or len(item) > 200 for item in value):
            raise ValueError("give at most 20 non-empty CSS selectors of up to 200 characters")
        return value

    @field_validator("viewports")
    @classmethod
    def _viewports(cls, value: list[list[int]]) -> list[list[int]]:
        if not value or len(value) > 4:
            raise ValueError("give 1 to 4 viewports")
        for pair in value:
            if len(pair) != 2 or not (240 <= pair[0] <= 3840 and 240 <= pair[1] <= 4000):
                raise ValueError("each viewport is [width, height] between 240 and 3840 / 4000")
        return value

    @field_validator("routes")
    @classmethod
    def _routes(cls, value: list[str]) -> list[str]:
        for route in value:
            if not ROUTE_RE.fullmatch(route):
                raise ValueError(f"{route!r} must be a URL path starting with '/'")
        return value

    @property
    def install_argv(self) -> list[str]:
        return parse_command_string(self.install)

    @property
    def start_argv(self) -> list[str]:
        return parse_command_string(self.start)


class DeviceConfig(_Strict):
    """One device of the on-device test matrix (ids are the backend's own)."""

    model: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,63}$")
    #: Android API level.
    version: str = Field(pattern=r"^[0-9]{1,3}$")
    locale: str = Field(default="en", pattern=r"^[a-z]{2,3}(_[A-Z]{2})?$")
    orientation: Literal["portrait", "landscape"] = "portrait"


_APK_PATH_RE = re.compile(r"[A-Za-z0-9_\-./*]{1,200}")


class DeviceTestsConfig(_Strict):
    """On-device tests (``device_tests:``): run on a pluggable backend after the sandbox checks.

    The sandbox only builds the APK (a ``build`` check); the backend, and its credentials, stay on
    the host. Absent section: no device tests.
    """

    #: A registered backend name; None: the ``DEVICE_TEST_BACKEND`` setting.
    backend: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,31}$")
    #: ``robo`` crawls the app (no test code); ``instrumentation`` runs the repository's own tests.
    kind: Literal["robo", "instrumentation"] = "robo"
    #: Where the build check leaves the APK: a path or glob relative to the repository root.
    apk: str
    test_apk: str | None = None
    devices: list[DeviceConfig] = Field(min_length=1, max_length=5)
    timeout_seconds: int = Field(default=300, gt=0, le=MAX_TIMEOUT_SECONDS)
    #: Refuse a configuration that could use more device time than this per run
    #: (devices x whole minutes of the timeout). A guard for metered backends.
    max_device_minutes: int = Field(default=20, gt=0, le=600)
    #: False (default): a finding is reported to the Reviewer but does not fail CI. A Robo test
    #: can find crashes unrelated to the change, so start advisory.
    required: bool = False

    @field_validator("apk", "test_apk")
    @classmethod
    def _apk_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parts = value.split("/")
        if (
            not _APK_PATH_RE.fullmatch(value)
            or value.startswith("/")
            or ".." in parts
            or "" in parts
        ):
            raise ValueError("a path or glob inside the repository, such as 'build/**/app-*.apk'")
        return value

    @model_validator(mode="after")
    def _consistent(self) -> DeviceTestsConfig:
        if self.kind == "instrumentation" and self.test_apk is None:
            raise ValueError("kind: instrumentation needs test_apk (the Android test APK)")
        if self.kind == "robo" and self.test_apk is not None:
            raise ValueError("test_apk is only for kind: instrumentation")
        minutes = len(self.devices) * -(-self.timeout_seconds // 60)
        if minutes > self.max_device_minutes:
            raise ValueError(
                f"{len(self.devices)} device(s) x {self.timeout_seconds}s can use {minutes} "
                f"device-minutes, over max_device_minutes ({self.max_device_minutes})"
            )
        return self


class ValidationConfig(_Strict):
    """The ordered checks for one repository."""

    version: Literal[1] = 1
    # Default for checks that do not set their own stop_on_failure.
    stop_on_failure: bool = False
    checks: list[CheckConfig] = Field(min_length=1)
    #: The sandbox image this repository's checks, baseline tests and coding agent run in (for a
    #: stack the default image lacks, such as Flutter). None: the factory's default image. The
    #: factory only starts images its sandbox policy allows by name prefix.
    image: str | None = Field(default=None, pattern=IMAGE_RE)
    #: The visual UI check (rendered pages, screenshots); None: not configured.
    preview: PreviewConfig | None = None
    #: On-device tests on a pluggable backend; None: not configured.
    device_tests: DeviceTestsConfig | None = None

    @model_validator(mode="after")
    def _flutter_preview_has_an_image(self) -> ValidationConfig:
        preview = self.preview
        if preview is not None and preview.kind == "flutter" and not (preview.image or self.image):
            raise ValueError(
                "preview.kind: flutter needs an image with the Flutter SDK: set the config's "
                "`image` (for example ai-factory-flutter:0.1.0)"
            )
        return self

    @model_validator(mode="after")
    def _unique_names(self) -> ValidationConfig:
        seen: dict[str, str] = {}
        duplicates: list[str] = []
        for check in self.checks:
            key = check.name.lower()
            if key in seen:
                duplicates.append(check.name)
            seen[key] = check.name
        if duplicates:
            raise ValueError(f"check names must be unique (case-insensitive): {duplicates}")
        return self

    def stops_on_failure(self, check: CheckConfig) -> bool:
        """Whether a failure of ``check`` ends the run (only a required check can)."""
        wanted = self.stop_on_failure if check.stop_on_failure is None else check.stop_on_failure
        return check.required and wanted


def describe_problems(errors: list[Any]) -> list[str]:
    """Pydantic error dicts as ``location: reason`` lines (never echoing input values)."""
    problems = []
    for err in errors:
        loc = ".".join(str(part) for part in err["loc"]) or "<root>"
        message = str(err["msg"]).removeprefix("Value error, ")
        problems.append(f"{loc}: {message}")
    return problems
