"""Frozen, strict pydantic models for the three policy files.

Every model forbids unknown keys and is immutable after validation. Sequences
are tuples, regexes are compiled during validation, and every number is bounded
by ``invariants.HARD_CAPS``. Cross-field rules that protect the hard
restrictions raise ``ValueError`` with a message starting with
``INVARIANT:`` so the loader can report them as ``policy.invariant``.
"""

from __future__ import annotations

import enum
import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

from gtaf_factory.policy_engine.invariants import (
    ALWAYS_DENIED_ENV_PREFIXES_FOR_SANDBOX,
    ALWAYS_DENIED_ENV_SUBSTRINGS_FOR_SANDBOX,
    ENGINEERING_RETRY_STEPS,
    KNOWN_AGENTS,
    KNOWN_TOOLS,
    MAX_BACKOFF_SECONDS,
    MAX_ENGINEERING_RESUMES,
    MAX_GLOBAL_RETRIES,
    MAX_RETRY_ATTEMPTS,
    MAX_REVIEW_ITERATIONS,
    MAX_SCHEMA_CORRECTION_ATTEMPTS,
    MIN_PRODUCTION_CREDENTIAL_PATTERNS,
    NEVER_ALLOWED_TOOLS,
    NON_RETRYABLE_CATEGORIES,
    TIMEOUT_BOUNDS_SECONDS,
)

ENV_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]*")
_EXECUTABLE_RE = re.compile(r"[a-z0-9][a-z0-9._+\-]*")
_BRANCH_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/\-]*")
_BRANCH_GLOB_RE = re.compile(r"[A-Za-z0-9*?\[\]][A-Za-z0-9._/*?\[\]\-]*")
_DOMAIN_RE = re.compile(r"(?:[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_PREFIX_RE = re.compile(r"[a-z0-9][a-z0-9\-]*/")
_SIZE_RE = re.compile(r"(\d+)([bkmg]?)")
_SIZE_FACTORS = {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}

KNOWN_COMMAND_CONTEXTS = ("validation", "agent_shell", "harness", "preview_session")
KNOWN_GATES = ("product_approval", "design_approval")
APPROVAL_DECISIONS = ("approve", "reject", "request_revision", "cancel")


class RetryCategory(enum.StrEnum):
    """Every failure category a retry policy may refer to (GitLab, sandbox, LLM, schema)."""

    INVALID_INPUT = "INVALID_INPUT"
    GITLAB_AUTH_FAILURE = "GITLAB_AUTH_FAILURE"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    REPOSITORY_NOT_FOUND = "REPOSITORY_NOT_FOUND"
    POLICY_VIOLATION = "POLICY_VIOLATION"
    BRANCH_ALREADY_EXISTS = "BRANCH_ALREADY_EXISTS"
    NO_CHANGES = "NO_CHANGES"
    GIT_CONFLICT = "GIT_CONFLICT"
    GIT_COMMAND_FAILED = "GIT_COMMAND_FAILED"
    RATE_LIMITED = "RATE_LIMITED"
    TIMEOUT = "TIMEOUT"
    NETWORK_ERROR = "NETWORK_ERROR"
    DOCKER_UNAVAILABLE = "DOCKER_UNAVAILABLE"
    IMAGE_NOT_FOUND = "IMAGE_NOT_FOUND"
    DOCKER_FAILURE = "DOCKER_FAILURE"
    LLM_API_ERROR = "LLM_API_ERROR"
    SCHEMA_VALIDATION = "SCHEMA_VALIDATION"
    INVALID_RESULT = "INVALID_RESULT"
    # A stage-level retry of a temporary infrastructure failure (network, GitLab, model
    # provider) after the call's own retries: longer waits, then the stage pauses (resumable)
    # instead of failing. See ``gtaf_factory.orchestrator.transient``.
    STAGE_TRANSIENT = "STAGE_TRANSIENT"


def parse_size(value: str) -> int:
    match = _SIZE_RE.fullmatch(value.strip().lower())
    if not match or int(match.group(1)) <= 0:
        raise ValueError(f"invalid size {value!r}; use e.g. 512m or 2g")
    return int(match.group(1)) * _SIZE_FACTORS[match.group(2)]


def compile_pattern(pattern: str, *, flags: int = 0) -> re.Pattern[str]:
    try:
        return re.compile(pattern, flags)
    except re.error as exc:
        raise ValueError(f"invalid regex {pattern!r}: {exc}") from None


def _invariant(message: str) -> ValueError:
    return ValueError(f"INVARIANT: {message}")


def _unique(values: tuple[str, ...], what: str) -> tuple[str, ...]:
    if len(set(values)) != len(values):
        raise ValueError(f"duplicate entries in {what}")
    return values


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _freeze(value: Mapping[Any, Any]) -> Mapping[Any, Any]:
    return MappingProxyType(dict(value))


def _serialize_mapping(value: Mapping[Any, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, item in value.items():
        name = key.value if isinstance(key, enum.Enum) else str(key)
        out[name] = item.model_dump(mode="json") if isinstance(item, BaseModel) else item
    return out


_FREEZE = AfterValidator(_freeze)
_SERIALIZE = PlainSerializer(_serialize_mapping, return_type=dict)


Executable = Annotated[StrictStr, Field(min_length=1, max_length=64)]
EnvName = Annotated[StrictStr, Field(min_length=1, max_length=128)]


def _check_executables(values: tuple[str, ...], what: str) -> tuple[str, ...]:
    for name in values:
        if "/" in name or "\\" in name or not _EXECUTABLE_RE.fullmatch(name):
            raise ValueError(
                f"invalid executable name {name!r} in {what}: must be a bare lowercase name "
                "without '/' or whitespace"
            )
    return _unique(values, what)


# ----- security_policy.yaml -------------------------------------------------------------


class BranchesPolicy(_Model):
    required_prefix: StrictStr
    name_pattern: StrictStr
    max_length: Annotated[StrictInt, Field(ge=20, le=255)]
    additional_protected: tuple[StrictStr, ...] = ()
    protected_globs: tuple[StrictStr, ...] = ()
    # Branches a Draft merge request may target. Exact names, no globs. Empty (the
    # default) allows none: the factory never picks a target on its own, so a missing list fails
    # closed instead of falling back to main/master.
    allowed_mr_targets: tuple[StrictStr, ...] = ()
    # The branch a Draft MR goes to when the repository has it (and it is on the allowlist); when
    # it does not, the MR goes to the branch the Engineering Agent branched from. The factory
    # never creates the branch (it may only create ``ai-factory/`` branches). None = always use
    # the engineering base branch.
    preferred_mr_target: StrictStr | None = None
    # True: the base branch a repository was registered with (its saved connection, or
    # GITLAB_BASE_BRANCH) is also a branch a Draft MR may target, without being listed in
    # ``allowed_mr_targets``. Adding a repository then needs no policy edit. The listed branches
    # still apply to the preferred target; the base must still be the branch the work was
    # branched from and a protected one (checked in code). False (the default when the key is
    # absent): only listed branches, as before.
    allow_repository_base_as_mr_target: StrictBool = False

    @field_validator("required_prefix")
    @classmethod
    def _prefix(cls, value: str) -> str:
        if not _PREFIX_RE.fullmatch(value):
            raise ValueError("required_prefix must look like 'ai-factory/'")
        return value

    @field_validator("name_pattern")
    @classmethod
    def _pattern(cls, value: str) -> str:
        compile_pattern(value, flags=re.ASCII)
        if not value.startswith("^") or not value.endswith("$"):
            raise ValueError("name_pattern must be anchored with ^ and $")
        return value

    @field_validator("additional_protected")
    @classmethod
    def _branches(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for name in value:
            if not _BRANCH_NAME_RE.fullmatch(name) or ".." in name:
                raise ValueError(f"invalid branch name {name!r}")
        return _unique(value, "additional_protected")

    @field_validator("allowed_mr_targets")
    @classmethod
    def _mr_targets(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for name in value:
            if not _BRANCH_NAME_RE.fullmatch(name) or ".." in name:
                raise ValueError(f"invalid branch name {name!r}")
        return _unique(value, "allowed_mr_targets")

    @model_validator(mode="after")
    def _preferred_target_is_allowed(self) -> BranchesPolicy:
        preferred = self.preferred_mr_target
        if preferred is not None:
            if not _BRANCH_NAME_RE.fullmatch(preferred) or ".." in preferred:
                raise ValueError(f"invalid branch name {preferred!r}")
            if preferred not in self.allowed_mr_targets:
                raise ValueError("preferred_mr_target must be one of allowed_mr_targets")
        return self

    @field_validator("protected_globs")
    @classmethod
    def _globs(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for glob in value:
            if not _BRANCH_GLOB_RE.fullmatch(glob) or ".." in glob:
                raise ValueError(f"invalid branch glob {glob!r}")
        return _unique(value, "protected_globs")

    @model_validator(mode="after")
    def _pattern_requires_prefix(self) -> BranchesPolicy:
        if not self.name_pattern.startswith("^" + re.escape(self.required_prefix)) and not (
            self.name_pattern.startswith("^" + self.required_prefix)
        ):
            raise ValueError("name_pattern must start with ^ followed by required_prefix")
        return self

    @property
    def compiled_pattern(self) -> re.Pattern[str]:
        return re.compile(self.name_pattern, re.ASCII)


class CommandContext(_Model):
    allowed_executables: tuple[StrictStr, ...]
    allowed_git_subcommands: tuple[StrictStr, ...] = ()

    @field_validator("allowed_executables")
    @classmethod
    def _execs(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _check_executables(value, "allowed_executables")

    @field_validator("allowed_git_subcommands")
    @classmethod
    def _git(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for sub in value:
            if not re.fullmatch(r"[a-z][a-z\-]*", sub):
                raise ValueError(f"invalid git subcommand {sub!r}")
        return _unique(value, "allowed_git_subcommands")


class CommandsPolicy(_Model):
    max_args: Annotated[StrictInt, Field(ge=1, le=256)]
    max_arg_length: Annotated[StrictInt, Field(ge=16, le=65536)]
    require_bare_executable: Literal[True]
    contexts: Annotated[dict[StrictStr, CommandContext], _FREEZE, _SERIALIZE]
    denied_executables: tuple[StrictStr, ...]
    denied_patterns: tuple[StrictStr, ...]

    @field_validator("contexts")
    @classmethod
    def _contexts(cls, value: Mapping[str, CommandContext]) -> Mapping[str, CommandContext]:
        unknown = set(value) - set(KNOWN_COMMAND_CONTEXTS)
        missing = set(KNOWN_COMMAND_CONTEXTS) - set(value)
        if unknown:
            raise ValueError(f"unknown command contexts: {sorted(unknown)}")
        if missing:
            raise ValueError(f"missing command contexts: {sorted(missing)}")
        return value

    @field_validator("denied_executables")
    @classmethod
    def _denied(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _check_executables(value, "denied_executables")

    @field_validator("denied_patterns")
    @classmethod
    def _patterns(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for pattern in value:
            compile_pattern(pattern)
        return _unique(value, "denied_patterns")

    @model_validator(mode="after")
    def _no_contradiction(self) -> CommandsPolicy:
        denied = set(self.denied_executables)
        for name, ctx in self.contexts.items():
            both = denied & set(ctx.allowed_executables)
            if both:
                raise ValueError(f"context {name!r} allows denied executables {sorted(both)}")
        return self

    @property
    def compiled_denied_patterns(self) -> tuple[re.Pattern[str], ...]:
        return tuple(re.compile(p) for p in self.denied_patterns)


class AgentTools(_Model):
    allowed: tuple[StrictStr, ...]
    shell_context: StrictStr | None = None

    @field_validator("allowed")
    @classmethod
    def _tools(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for tool in value:
            if tool in NEVER_ALLOWED_TOOLS:
                raise _invariant(f"tool {tool!r} can never be granted to an agent")
            if tool not in KNOWN_TOOLS:
                raise ValueError(f"unknown tool {tool!r}; known: {sorted(KNOWN_TOOLS)}")
        return _unique(value, "allowed tools")

    @model_validator(mode="after")
    def _shell(self) -> AgentTools:
        if "shell" in self.allowed and self.shell_context is None:
            raise ValueError("an agent with the 'shell' tool needs a shell_context")
        if self.shell_context is not None and self.shell_context not in KNOWN_COMMAND_CONTEXTS:
            raise ValueError(f"unknown shell_context {self.shell_context!r}")
        return self


class ToolsPolicy(_Model):
    agents: Annotated[dict[StrictStr, AgentTools], _FREEZE, _SERIALIZE]

    @field_validator("agents")
    @classmethod
    def _agents(cls, value: Mapping[str, AgentTools]) -> Mapping[str, AgentTools]:
        unknown = set(value) - KNOWN_AGENTS
        if unknown:
            raise ValueError(f"unknown agents: {sorted(unknown)}")
        return value


class ComponentCredentials(_Model):
    allowed: tuple[EnvName, ...]

    @field_validator("allowed")
    @classmethod
    def _names(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for name in value:
            if not ENV_NAME_RE.fullmatch(name):
                raise ValueError(f"invalid environment variable name {name!r}")
        return _unique(value, "allowed credentials")


REQUIRED_COMPONENTS = ("gitlab_module", "llm_client", "database", "agents", "sandbox_container")


def _is_production_name(name: str, extra: tuple[str, ...] = ()) -> bool:
    return any(
        re.search(p, name, re.IGNORECASE) for p in (*MIN_PRODUCTION_CREDENTIAL_PATTERNS, *extra)
    )


def _sandbox_always_denied(name: str) -> bool:
    return name.startswith(ALWAYS_DENIED_ENV_PREFIXES_FOR_SANDBOX) or any(
        s in name for s in ALWAYS_DENIED_ENV_SUBSTRINGS_FOR_SANDBOX
    )


class CredentialsPolicy(_Model):
    components: Annotated[dict[StrictStr, ComponentCredentials], _FREEZE, _SERIALIZE]
    additional_production_patterns: tuple[StrictStr, ...] = ()

    @field_validator("additional_production_patterns")
    @classmethod
    def _patterns(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for pattern in value:
            compile_pattern(pattern, flags=re.IGNORECASE)
        return _unique(value, "additional_production_patterns")

    @model_validator(mode="after")
    def _boundaries(self) -> CredentialsPolicy:
        unknown = set(self.components) - set(REQUIRED_COMPONENTS)
        missing = set(REQUIRED_COMPONENTS) - set(self.components)
        if unknown:
            raise ValueError(f"unknown credential components: {sorted(unknown)}")
        if missing:
            raise ValueError(f"missing credential components: {sorted(missing)}")
        if self.components["agents"].allowed:
            raise _invariant("agents may not be granted any credential")
        for component, creds in self.components.items():
            for name in creds.allowed:
                if _is_production_name(name, self.additional_production_patterns):
                    raise _invariant(f"{component} may not hold production credential {name!r}")
        for name in self.components["sandbox_container"].allowed:
            if _sandbox_always_denied(name):
                raise _invariant(f"sandbox_container may never receive {name!r}")
        return self


class SandboxLimits(_Model):
    memory: StrictStr
    cpus: StrictFloat | StrictInt
    pids: Annotated[StrictInt, Field(ge=16, le=4096)]
    nofile: Annotated[StrictInt, Field(ge=64, le=65536)]
    tmpfs_size: StrictStr
    max_workspace_bytes: Annotated[StrictInt, Field(gt=0)]
    max_output_bytes: Annotated[StrictInt, Field(gt=0, le=50_000_000)]

    @field_validator("memory", "tmpfs_size")
    @classmethod
    def _size(cls, value: str) -> str:
        parse_size(value)
        return value

    @field_validator("cpus")
    @classmethod
    def _cpus(cls, value: float) -> float:
        if not 0 < value <= 64:
            raise ValueError("cpus must be in (0, 64]")
        return float(value)


class SandboxCeilings(_Model):
    memory: StrictStr
    cpus: StrictFloat | StrictInt
    timeout_seconds: Annotated[StrictInt, Field(gt=0)]
    #: What a check may ask for beyond ``limits.pids`` (a JVM build runs hundreds of threads, and
    #: every thread counts). Omitted: ``limits.pids`` is the ceiling.
    pids: Annotated[StrictInt, Field(gt=0, le=8192)] | None = None

    @field_validator("memory")
    @classmethod
    def _size(cls, value: str) -> str:
        parse_size(value)
        return value

    @field_validator("cpus")
    @classmethod
    def _cpus(cls, value: float) -> float:
        if not 0 < value <= 64:
            raise ValueError("cpus must be in (0, 64]")
        return float(value)

    @field_validator("timeout_seconds")
    @classmethod
    def _timeout(cls, value: int) -> int:
        low, high = TIMEOUT_BOUNDS_SECONDS["sandbox_agent"]
        if not 1 <= value <= high:
            raise ValueError(f"ceilings.timeout_seconds must be <= {high}")
        return value


class SandboxNetwork(_Model):
    # "bridge" is deliberately not accepted here (it stays behind an env flag).
    default_mode: Literal["none", "proxy"]
    agent_step_mode: Literal["none", "proxy"]
    egress_allowlist: tuple[StrictStr, ...] = ()

    @field_validator("egress_allowlist")
    @classmethod
    def _domains(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for domain in value:
            if not _DOMAIN_RE.fullmatch(domain):
                raise ValueError(f"invalid egress domain {domain!r}")
        return _unique(value, "egress_allowlist")


class SandboxSection(_Model):
    limits: SandboxLimits
    ceilings: SandboxCeilings
    network: SandboxNetwork
    git_read_only: StrictBool
    max_file_bytes: Annotated[StrictInt, Field(gt=0, le=1024**3)]
    additional_forbidden_file_patterns: tuple[StrictStr, ...] = ()
    # Repository paths a coding run may not change (CI configuration and the like); see
    # ``gtaf_factory.policy_engine.paths`` for the pattern syntax. Additive to the code minimum.
    forbidden_change_paths: tuple[StrictStr, ...] = ()

    @field_validator("additional_forbidden_file_patterns")
    @classmethod
    def _patterns(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for pattern in value:
            if not pattern or "/" in pattern or "\\" in pattern:
                raise ValueError(f"invalid file pattern {pattern!r}")
        return _unique(value, "additional_forbidden_file_patterns")

    @field_validator("forbidden_change_paths")
    @classmethod
    def _change_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for pattern in value:
            if (
                not pattern.strip()
                or "\\" in pattern
                or "\x00" in pattern
                or pattern.startswith("/")
                or ".." in pattern.split("/")
            ):
                raise ValueError(f"invalid forbidden change path {pattern!r}")
        return _unique(value, "forbidden_change_paths")

    @model_validator(mode="after")
    def _ceilings_cover_limits(self) -> SandboxSection:
        if parse_size(self.ceilings.memory) < parse_size(self.limits.memory):
            raise ValueError("ceilings.memory is below limits.memory")
        if float(self.ceilings.cpus) < float(self.limits.cpus):
            raise ValueError("ceilings.cpus is below limits.cpus")
        if self.ceilings.pids is not None and self.ceilings.pids < self.limits.pids:
            raise ValueError("ceilings.pids is below limits.pids")
        return self


_DEFAULT_TEST_PATHS = (
    "tests/**",
    "test/**",
    "**/tests/**",
    "**/test/**",
    "**/__tests__/**",
    "**/*.test.*",
    "**/*.spec.*",
    "**/test_*.py",
    "**/*_test.py",
    "**/*_test.go",
    "**/*_test.dart",
    "**/src/test/**",
    "**/androidTest/**",
)
_DEFAULT_WATCHED_FILES = (
    "requirements*.txt",
    "Pipfile",
    "poetry.lock",
    "go.mod",
    "Cargo.toml",
    "Gemfile",
    "composer.json",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "settings.gradle",
    "settings.gradle.kts",
    "Dockerfile*",
    "docker-compose*.yml",
    "Makefile",
)


class RiskyChangesSection(_Model):
    """A pushed change set a person must look at before CI runs on it (red-team G3/G4).

    ``engineering.risky_changes`` flags: deleting any file under ``test_paths``; deleting more than
    ``max_deleted_files`` files; a changed ``package.json`` lifecycle script or dependency, a
    changed ``pyproject.toml`` / ``pubspec.yaml`` dependency; and any change to ``watched_files``
    (other dependency manifests and build files, matched against the file name).
    """

    enabled: StrictBool = True
    max_deleted_files: Annotated[StrictInt, Field(ge=0, le=100_000)] = 10
    test_paths: tuple[StrictStr, ...] = _DEFAULT_TEST_PATHS
    watched_files: tuple[StrictStr, ...] = _DEFAULT_WATCHED_FILES


class SecurityPolicy(_Model):
    version: Literal[1]
    branches: BranchesPolicy
    commands: CommandsPolicy
    tools: ToolsPolicy
    credentials: CredentialsPolicy
    sandbox: SandboxSection
    risky_changes: RiskyChangesSection = RiskyChangesSection()

    @model_validator(mode="after")
    def _shell_contexts_exist(self) -> SecurityPolicy:
        for agent, tools in self.tools.agents.items():
            if tools.shell_context and tools.shell_context not in self.commands.contexts:
                raise ValueError(f"agent {agent!r} uses an undefined shell_context")
        return self


# ----- retry_policy.yaml ----------------------------------------------------------------


class Timeouts(_Model):
    llm_call: StrictInt
    gitlab_api: StrictInt
    git_command: StrictInt
    docker_cli: StrictInt
    sandbox_agent: StrictInt
    sandbox_validation: StrictInt
    ci_step: StrictInt

    @model_validator(mode="after")
    def _bounds(self) -> Timeouts:
        for name, (low, high) in TIMEOUT_BOUNDS_SECONDS.items():
            value = getattr(self, name)
            if not low <= value <= high:
                raise ValueError(f"timeouts_seconds.{name}={value} is outside [{low}, {high}]")
        return self


class RetrySpec(_Model):
    """A fully resolved retry specification (``max_attempts`` counts the first attempt)."""

    max_attempts: Annotated[StrictInt, Field(ge=1, le=MAX_RETRY_ATTEMPTS)]
    backoff_base_seconds: Annotated[StrictFloat | StrictInt, Field(ge=0, le=MAX_BACKOFF_SECONDS)]
    backoff_factor: Annotated[StrictFloat | StrictInt, Field(ge=1, le=10)]
    backoff_max_seconds: Annotated[StrictFloat | StrictInt, Field(ge=0, le=MAX_BACKOFF_SECONDS)]
    jitter: StrictBool
    honor_retry_after: StrictBool = False

    @model_validator(mode="after")
    def _ordered(self) -> RetrySpec:
        if self.backoff_max_seconds < self.backoff_base_seconds:
            raise ValueError("backoff_max_seconds must be >= backoff_base_seconds")
        return self

    def delay(self, attempt: int, rng: float = 1.0) -> float:
        """Seconds before retry number ``attempt`` (0-based); equal jitter in [d/2, d]."""
        ceiling = min(
            float(self.backoff_max_seconds),
            float(self.backoff_base_seconds) * float(self.backoff_factor) ** attempt,
        )
        return ceiling * (0.5 + 0.5 * rng) if self.jitter else ceiling


class PartialRetrySpec(_Model):
    max_attempts: Annotated[StrictInt, Field(ge=1, le=MAX_RETRY_ATTEMPTS)] | None = None
    backoff_base_seconds: (
        Annotated[StrictFloat | StrictInt, Field(ge=0, le=MAX_BACKOFF_SECONDS)] | None
    ) = None
    backoff_factor: Annotated[StrictFloat | StrictInt, Field(ge=1, le=10)] | None = None
    backoff_max_seconds: (
        Annotated[StrictFloat | StrictInt, Field(ge=0, le=MAX_BACKOFF_SECONDS)] | None
    ) = None
    jitter: StrictBool | None = None
    honor_retry_after: StrictBool | None = None


class Retries(_Model):
    default: RetrySpec
    by_category: Annotated[dict[RetryCategory, PartialRetrySpec], _FREEZE, _SERIALIZE] = Field(
        default_factory=dict, validate_default=True
    )

    @model_validator(mode="after")
    def _non_retryable(self) -> Retries:
        for category, spec in self.by_category.items():
            if category.value in NON_RETRYABLE_CATEGORIES and (spec.max_attempts or 1) > 1:
                raise _invariant(
                    f"category {category.value} is non-retryable; max_attempts must be 1"
                )
            merged = self.default.model_dump() | {
                k: v for k, v in spec.model_dump().items() if v is not None
            }
            RetrySpec.model_validate(merged)  # the merged spec must be consistent too
        return self


class EngineeringRetry(_Model):
    """Retry limits of the engineering step (``run_engineering``), on top of ``retries``.

    ``by_step`` overrides the per-category spec for one step (for example the harness gets
    fewer rate-limit attempts than a GitLab call); ``global_max_retries`` caps the retries of
    all steps of one run together; ``max_resumes`` caps how often a failed iteration may be
    resumed. Defaults apply when the YAML has no ``engineering`` section.
    """

    global_max_retries: Annotated[StrictInt, Field(ge=0, le=MAX_GLOBAL_RETRIES)] = 6
    max_resumes: Annotated[StrictInt, Field(ge=0, le=MAX_ENGINEERING_RESUMES)] = 10
    by_step: Annotated[
        dict[StrictStr, dict[RetryCategory, PartialRetrySpec]], _FREEZE, _SERIALIZE
    ] = Field(default_factory=dict, validate_default=True)

    @model_validator(mode="after")
    def _steps(self) -> EngineeringRetry:
        for step, overrides in self.by_step.items():
            if step not in ENGINEERING_RETRY_STEPS:
                raise ValueError(
                    f"engineering.by_step: unknown step {step!r}; "
                    f"use one of {sorted(ENGINEERING_RETRY_STEPS)}"
                )
            for category, spec in overrides.items():
                if category.value in NON_RETRYABLE_CATEGORIES and (spec.max_attempts or 1) > 1:
                    raise _invariant(
                        f"category {category.value} is non-retryable; max_attempts must be 1"
                    )
        return self


class SchemaValidation(_Model):
    max_correction_attempts: Annotated[StrictInt, Field(ge=0, le=MAX_SCHEMA_CORRECTION_ATTEMPTS)]


class ReviewLoopSpec(_Model):
    """The Engineering <-> CI <-> Review loop's bound.

    ``max_engineering_iterations`` is the maximum number of engineering runs per workflow: the
    first run plus its corrections, whatever sent each back (CI or the Reviewer). A human can grant
    a workflow more (``max_granted_iterations`` per decision); this value itself is never changed
    at runtime. ``on_exhaustion`` is what a workflow that reached it becomes.
    """

    max_engineering_iterations: Annotated[StrictInt, Field(ge=1, le=MAX_REVIEW_ITERATIONS)]
    on_exhaustion: Literal["human_intervention_required", "failed"]
    # The most extra runs one human decision may grant.
    max_granted_iterations: Annotated[StrictInt, Field(ge=1, le=MAX_REVIEW_ITERATIONS)] = 2


class CiGateSpec(_Model):
    """How the CI gate classifies what it cannot decide from the result alone."""

    # A required check that timed out: the code's fault (Engineering can retry) or not (FAILED).
    required_timeout: Literal["correctable", "non_correctable"] = "correctable"


class RetryPolicy(_Model):
    version: Literal[1]
    timeouts_seconds: Timeouts
    retries: Retries
    schema_validation: SchemaValidation
    review_loop: ReviewLoopSpec
    engineering: EngineeringRetry = Field(default_factory=EngineeringRetry)
    ci_gate: CiGateSpec = Field(default_factory=CiGateSpec)


# ----- approval_policy.yaml -------------------------------------------------------------


class Gate(_Model):
    allowed_decisions: tuple[Literal["approve", "reject", "request_revision", "cancel"], ...]
    comment_required_for: tuple[
        Literal["approve", "reject", "request_revision", "cancel"], ...
    ] = ()

    @model_validator(mode="after")
    def _subset(self) -> Gate:
        if not self.allowed_decisions:
            raise ValueError("a gate needs at least one allowed decision")
        _unique(tuple(self.allowed_decisions), "allowed_decisions")
        if not set(self.comment_required_for) <= set(self.allowed_decisions):
            raise ValueError("comment_required_for must be a subset of allowed_decisions")
        return self


class ApprovalPolicy(_Model):
    version: Literal[1]
    gates: Annotated[dict[StrictStr, Gate], _FREEZE, _SERIALIZE]

    @field_validator("gates")
    @classmethod
    def _gates(cls, value: Mapping[str, Gate]) -> Mapping[str, Gate]:
        for name in value:
            if "merge" in name or "deploy" in name or "release" in name:
                raise _invariant(
                    f"gate {name!r}: merge/release decisions happen in GitLab and are never "
                    "made by the factory"
                )
        unknown = set(value) - set(KNOWN_GATES)
        if unknown:
            raise ValueError(f"unknown approval gates: {sorted(unknown)}")
        missing = set(KNOWN_GATES) - set(value)
        if missing:
            raise ValueError(f"missing approval gates: {sorted(missing)}")
        return value


__all__ = [
    "APPROVAL_DECISIONS",
    "ApprovalPolicy",
    "CiGateSpec",
    "KNOWN_COMMAND_CONTEXTS",
    "RetryCategory",
    "RetryPolicy",
    "RetrySpec",
    "ReviewLoopSpec",
    "SecurityPolicy",
    "parse_size",
]
