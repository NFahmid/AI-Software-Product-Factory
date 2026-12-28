"""Stable rule IDs used in errors, audit events and tests. Never rename these."""

from __future__ import annotations

from typing import Final

BRANCH_PROTECTED: Final = "branch.protected"
BRANCH_PREFIX: Final = "branch.prefix"
BRANCH_PATTERN: Final = "branch.pattern"
BRANCH_BASE: Final = "branch.base"
MR_TARGET_NOT_ALLOWED: Final = "mr.target_not_allowed"
MR_TARGET_MISSING: Final = "mr.target_missing"
COMMAND_SHAPE: Final = "command.shape"
COMMAND_NOT_ALLOWED: Final = "command.not_allowed"
COMMAND_DENIED_EXECUTABLE: Final = "command.denied_executable"
COMMAND_DENIED_PATTERN: Final = "command.denied_pattern"
COMMAND_GIT_SUBCOMMAND: Final = "command.git_subcommand"
TOOL_UNKNOWN: Final = "tool.unknown"
TOOL_NOT_ALLOWED: Final = "tool.not_allowed"
TOOL_NEVER_ALLOWED: Final = "tool.never_allowed"
CREDENTIAL_COMPONENT: Final = "credential.component"
CREDENTIAL_NOT_ALLOWED: Final = "credential.not_allowed"
CREDENTIAL_PRODUCTION_PATTERN: Final = "credential.production_pattern"
CREDENTIAL_SANDBOX_DENIED: Final = "credential.sandbox_denied"
ACTION_FORBIDDEN: Final = "action.forbidden"
APPROVAL_AI_ACTOR: Final = "approval.ai_actor"
APPROVAL_DECISION: Final = "approval.decision"
APPROVAL_COMMENT_REQUIRED: Final = "approval.comment_required"
CHANGE_PATH_FORBIDDEN: Final = "change.path_forbidden"
POLICY_INVARIANT: Final = "policy.invariant"

ALL_RULE_IDS: Final[frozenset[str]] = frozenset(
    value for name, value in dict(globals()).items() if name.isupper() and isinstance(value, str)
)
