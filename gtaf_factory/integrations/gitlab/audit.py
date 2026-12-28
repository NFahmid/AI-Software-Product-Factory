"""GitLab audit event types.

``AuditEvent``, ``AuditSink`` and ``LoggingAuditSink`` moved to
``gtaf_factory.factory_common.audit`` and are re-exported here so existing imports keep
working.
"""

from __future__ import annotations

import enum

from gtaf_factory.factory_common.audit import AuditEvent, AuditSink, LoggingAuditSink


class GitLabAuditEventType(enum.StrEnum):
    REPOSITORY_VERIFIED = "gitlab.repository_verified"
    BRANCH_CREATED = "gitlab.branch_created"
    BRANCH_REUSED = "gitlab.branch_reused"
    COMMIT_CREATED = "gitlab.commit_created"
    BRANCH_PUSHED = "gitlab.branch_pushed"
    DIFF_RETRIEVED = "gitlab.diff_retrieved"
    MR_CREATED = "gitlab.mr_created"
    MR_REUSED = "gitlab.mr_reused"
    MR_REPLIED = "gitlab.mr_replied"
    POLICY_VIOLATION = "gitlab.policy_violation"
    FAILURE = "gitlab.failure"


__all__ = ["AuditEvent", "AuditSink", "GitLabAuditEventType", "LoggingAuditSink"]
