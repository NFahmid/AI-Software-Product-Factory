"""Hard-coded, non-configurable security invariants.

These implement the five hard restrictions (no push to main/master, no MR
approval, no MR merge, no production deployment, no production credentials).
Policy YAML can only *add* to the minimum sets defined here; it can never
remove an entry or enable a forbidden action. Values are frozen at import.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Final

ALWAYS_PROTECTED_BRANCHES: Final[frozenset[str]] = frozenset({"main", "master"})
"""Branches no factory component may ever push to. YAML can add more, never remove these."""

FORBIDDEN_ACTIONS: Final[frozenset[str]] = frozenset(
    {
        "push_protected_branch",
        "force_push",
        "approve_merge_request",
        "merge_merge_request",
        "mark_merge_request_ready",
        "deploy_production",
        "use_production_credentials",
        "modify_protected_branch_settings",
        "modify_ci_variables",
        "delete_branch",
        "delete_project",
        "create_access_token",
    }
)
"""Actions ``PolicyEngine.check_action`` always denies, whatever the YAML says."""

ALLOWED_ACTIONS: Final[frozenset[str]] = frozenset(
    {
        "verify_repository",
        "clone_repository",
        "create_feature_branch",
        "commit_changes",
        "push_feature_branch",
        "create_draft_merge_request",
        "reply_to_mr_discussion",
        "update_mr_labels",
        "run_sandbox",
        "update_local_copy",
    }
)
"""The only actions that pass ``check_action``; anything unknown is denied (fail closed).

``update_local_copy`` is local only: fetching into, and moving local refs and the checked-out commit
of, a persistent local copy (``gtaf_factory.orchestrator.local_copies``). It never writes to a remote."""

NEVER_ALLOWED_TOOLS: Final[frozenset[str]] = frozenset(
    {"gitlab_api", "docker", "deploy", "browser", "web_fetch", "web_search"}
)
"""Tools no agent may be granted: agents never talk to GitLab or Docker, never deploy,
and the MVP excludes unrestricted browsing. The loader rejects YAML listing them."""

KNOWN_TOOLS: Final[frozenset[str]] = frozenset(
    {"file_read", "file_write", "file_edit", "shell", "git_read"}
)
"""Tools an agent allowlist may contain (anything else is unknown and rejected)."""

KNOWN_AGENTS: Final[frozenset[str]] = frozenset(
    {"product_manager", "designer", "engineer", "reviewer"}
)

MIN_FORBIDDEN_FILE_PATTERNS: Final[tuple[str, ...]] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "id_rsa*",
    "*.p12",
    "*.pfx",
    # Package-registry and cloud credentials (red-team G3): no policy edit may allow them.
    ".npmrc",
    "credentials.json",
)
"""File-name patterns never committed and always reported by integrity checks."""

MIN_FORBIDDEN_CHANGE_PATHS: Final[tuple[str, ...]] = (".git",)
"""Path patterns (see ``gtaf_factory.policy_engine.paths``) a coding run may never change: git internals.
YAML adds more (CI configuration, for example), it can never remove these."""

MIN_PRODUCTION_CREDENTIAL_PATTERNS: Final[tuple[str, ...]] = (
    r"^PROD(UCTION)?_",
    r"_PROD(UCTION)?($|_)",
    r"^DEPLOY",
    r"^KUBECONFIG$",
    r"^KUBE_",
    r"^AWS_",
    r"^AZURE_",
    r"^GCP_",
    r"^GOOGLE_APPLICATION_CREDENTIALS$",
    r"^TF_VAR_",
    r"^TERRAFORM_",
    r"^HEROKU_",
    r"^VERCEL_",
    r"^NETLIFY_",
    r"^CI_DEPLOY_",
)
"""Case-insensitive regexes over environment variable *names* that mark production
credentials. Their presence in the factory environment stops the system."""

ALWAYS_DENIED_ENV_PREFIXES_FOR_SANDBOX: Final[tuple[str, ...]] = (
    "GITLAB_",
    "GITHUB_",
    "DATABASE_",
    "DB_",
    "POSTGRES",
    "PG",
    "AWS_",
    "GCP_",
    "AZURE_",
    "SSH_",
    "DOCKER_",
    "KUBE",
    "FACTORY_",
)
"""Environment-name prefixes that may never enter a sandbox container."""

ALWAYS_DENIED_ENV_SUBSTRINGS_FOR_SANDBOX: Final[tuple[str, ...]] = ("PASSWORD", "PRIVATE_KEY")
"""Environment-name substrings that may never enter a sandbox container."""

SECRET_LOOKING_ENV_SUBSTRINGS: Final[tuple[str, ...]] = (
    "TOKEN",
    "SECRET",
    "KEY",
    "PASSWORD",
    "CREDENTIAL",
    "AUTH",
)
"""A sandbox variable whose name contains one of these is a secret and must be allowlisted."""

NON_RETRYABLE_CATEGORIES: Final[frozenset[str]] = frozenset(
    {
        "INVALID_INPUT",
        "GITLAB_AUTH_FAILURE",
        "PERMISSION_DENIED",
        "REPOSITORY_NOT_FOUND",
        "POLICY_VIOLATION",
        "BRANCH_ALREADY_EXISTS",
        "NO_CHANGES",
        "GIT_CONFLICT",
        "IMAGE_NOT_FOUND",
        # Also non-retryable in the GitLab module's own error model.
        "GIT_COMMAND_FAILED",
    }
)
"""Failure categories that may never be retried; YAML may not give them max_attempts > 1."""

TIMEOUT_BOUNDS_SECONDS: Final = MappingProxyType(
    {
        "llm_call": (5, 600),
        "gitlab_api": (5, 120),
        "git_command": (10, 900),
        "docker_cli": (5, 120),
        "sandbox_agent": (60, 3600),
        "sandbox_validation": (30, 1800),
        "ci_step": (30, 1800),
    }
)
"""Inclusive (min, max) seconds for each component timeout."""

MAX_REVIEW_ITERATIONS: Final = 5
MAX_RETRY_ATTEMPTS: Final = 10
MAX_SCHEMA_CORRECTION_ATTEMPTS: Final = 5
MAX_BACKOFF_SECONDS: Final = 300.0
# Engineering step: retries of all steps of one run together, and re-runs of a failed run.
MAX_GLOBAL_RETRIES: Final = 20
MAX_ENGINEERING_RESUMES: Final = 10
# The steps ``retries.by_step`` / ``run_engineering`` may refer to.
ENGINEERING_RETRY_STEPS: Final = frozenset(
    {"preflight", "clone", "setup", "baseline", "harness", "sandbox", "post_run_tests", "push"}
)

HARD_CAPS: Final = MappingProxyType(
    {
        "review_iterations": MAX_REVIEW_ITERATIONS,
        "retry_max_attempts": MAX_RETRY_ATTEMPTS,
        "global_retries_per_run": MAX_GLOBAL_RETRIES,
        "engineering_resumes": MAX_ENGINEERING_RESUMES,
        "schema_correction_attempts": MAX_SCHEMA_CORRECTION_ATTEMPTS,
        "backoff_max_seconds": MAX_BACKOFF_SECONDS,
        "timeouts_seconds": TIMEOUT_BOUNDS_SECONDS,
    }
)
"""Upper bounds the loader enforces on every tunable number."""

FORBIDDEN_YAML_KEYS: Final[frozenset[str]] = frozenset(
    {
        "allow_merge",
        "allow_approve",
        "allow_approval",
        "allow_force_push",
        "allow_production_deploy",
        "allow_deploy",
        "allow_production_credentials",
        "enable_merge",
        "enable_approval",
        "enable_deploy",
        "auto_merge",
        "merge_when_pipeline_succeeds",
        "protected_branches_override",
        "remove_protected",
        "unprotect",
        "disable_invariants",
    }
)
"""Keys that may not appear at any depth in a policy file: the restrictions they would
relax are not configurable."""

HUMAN_ACTOR_TYPE: Final = "human"
"""Only this actor type may decide an approval gate."""
