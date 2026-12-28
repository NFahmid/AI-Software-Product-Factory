"""Branch-name building/validation and protected-branch guards.

The rules themselves (required prefix, name pattern, maximum length, protected
branches and globs) live in the policy engine (``policies/security_policy.yaml``
plus the hard-coded ``main``/``master`` invariant). This module only builds the
name and translates policy denials into the GitLab module's own errors. A push
is only ever attempted for a name that passes ``assert_branch_is_writable``.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection
from fnmatch import fnmatchcase

from gtaf_factory.integrations.gitlab.errors import InvalidInputError, PolicyViolationError
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.policy_engine import PolicyViolationError as EnginePolicyViolation

MAX_SLUG_LENGTH = 40
FALLBACK_SLUG = "feature"

# [0-9] rather than \d: \d also matches non-ASCII digits in str patterns.
STORY_ID_RE = re.compile(r"US-[0-9]{3,6}")
# Safe shape for branch names that come from GitLab (base/target), not from us.
_SAFE_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/\-]*")


def slugify_title(title: str, max_length: int = MAX_SLUG_LENGTH) -> str:
    """ASCII-fold, lowercase, collapse non-alphanumerics to ``-``; never empty."""
    folded = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", folded.lower()).strip("-")
    slug = slug[:max_length].strip("-")
    return slug or FALLBACK_SLUG


def validate_story_id(story_id: str) -> str:
    if not isinstance(story_id, str) or not STORY_ID_RE.fullmatch(story_id):
        raise InvalidInputError(
            "story_id must match 'US-' followed by 3 to 6 digits", details={"story_id": story_id}
        )
    return story_id


def build_branch_name(
    story_id: str, title: str, engine: PolicyEngine, *, workflow_id: str | None = None
) -> str:
    """Build e.g. ``ai-factory/US-001-reading-schedule`` (prefix from the policy)."""
    validate_story_id(story_id)
    name = f"{engine.branch_prefix}{story_id}-{slugify_title(title)}"
    validate_branch_name(name, engine, workflow_id=workflow_id)
    return name


def workflow_branch_name(branch: str, workflow_id: str, engine: PolicyEngine) -> str:
    """``branch`` made unique to one workflow: ``<branch>-<first 8 hex of the workflow id>``.

    Used when the usual name (story number and title) is already taken by someone else's work on
    the remote, for example an earlier merge request with the same story number and title. The
    result passes the same policy checks; a name too long for the policy is shortened before the
    suffix, never after it.
    """
    suffix = re.sub(r"[^0-9a-f]", "", str(workflow_id).lower())[:8]
    if not suffix:
        raise InvalidInputError("workflow id has no usable characters", details={})
    base = branch
    while True:
        name = f"{base}-{suffix}"
        try:
            return validate_branch_name(name, engine, workflow_id=str(workflow_id))
        except InvalidInputError:
            shorter = base[:-1].rstrip("-")
            if len(shorter) < len(engine.branch_prefix) + 6 or shorter == base:
                raise
            base = shorter


def validate_branch_name(name: str, engine: PolicyEngine, *, workflow_id: str | None = None) -> str:
    """Enforce the feature-branch shape from the policy. Raises ``InvalidInputError``."""
    try:
        engine.check_branch_name(name, workflow_id=workflow_id, component="gitlab_module")
    except EnginePolicyViolation as exc:
        raise InvalidInputError(
            f"invalid branch name: {exc.message}", details={**exc.details, "rule_id": exc.rule_id}
        ) from None
    return name


def validate_ref_name(name: str, *, what: str = "branch") -> str:
    """Minimal safety check for branch names supplied by GitLab/config (base, target)."""
    if (
        not isinstance(name, str)
        or not _SAFE_REF_RE.fullmatch(name)
        or ".." in name
        or name.endswith(("/", ".lock", "."))
        or "//" in name
        or len(name) > 255
    ):
        raise InvalidInputError(f"unsafe {what} name", details={what: str(name)[:200]})
    return name


def _normalise(name: str) -> str:
    name = name.strip()
    return name.removeprefix("refs/heads/").casefold()


def is_protected(name: str, protected: Collection[str]) -> bool:
    """True if ``name`` equals or matches (GitLab wildcard syntax) an entry of ``protected``.

    Used to interpret the protected-branch list *reported by GitLab*; the
    factory's own protected set is enforced by the policy engine.
    """
    candidate = _normalise(name)
    return any(fnmatchcase(candidate, _normalise(entry)) for entry in protected if entry.strip())


def assert_branch_is_writable(
    name: str,
    engine: PolicyEngine,
    *,
    base_branch: str | None = None,
    extra_protected: Collection[str] = (),
    workflow_id: str | None = None,
) -> str:
    """Raise ``PolicyViolationError`` unless ``name`` is a safe feature branch.

    ``extra_protected`` carries branches GitLab reports as protected and the
    project's default branch; the policy's own protected set always applies.
    """
    try:
        engine.check_branch_writable(
            name,
            base_branch=base_branch,
            extra_protected=extra_protected,
            workflow_id=workflow_id,
            component="gitlab_module",
        )
    except EnginePolicyViolation as exc:
        raise PolicyViolationError(
            exc.message, details={**exc.details, "rule_id": exc.rule_id}
        ) from None
    return name
