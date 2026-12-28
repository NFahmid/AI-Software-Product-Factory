"""ORM models package.

Importing this module registers every model on `Base.metadata`, which is
what Alembic's `env.py` and `alembic revision --autogenerate` rely on.
Import order matters only for resolving the string-based relationship
annotations below (Workflow is referenced by every child model).
"""

from gtaf_factory.database.models.agent_execution import AgentExecution, AgentExecutionStatus
from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEvent, AuditEventType
from gtaf_factory.database.models.automation import (
    AutomationSession,
    AutomationState,
    AutomationTask,
    AutomationTaskState,
)
from gtaf_factory.database.models.checkpoint import Checkpoint, CheckpointStatus
from gtaf_factory.database.models.clickup_link import ClickUpLink
from gtaf_factory.database.models.local_copy import (
    LocalCopy,
    LocalCopyStatus,
    LocalCopyVersion,
    LocalVersionStatus,
)
from gtaf_factory.database.models.mr_sync import MrFeedbackThread, MrSyncState
from gtaf_factory.database.models.repo_connection import LlmKeySource, RepoConnection
from gtaf_factory.database.models.repo_profile import RepoProfile
from gtaf_factory.database.models.self_improve_finding import SelfImproveFinding
from gtaf_factory.database.models.self_improve_job import (
    SelfImproveJob,
    SelfImproveJobKind,
    SelfImproveJobStatus,
    SelfImproveVerdict,
)
from gtaf_factory.database.models.stack_proposal import StackProposal, StackProposalStatus
from gtaf_factory.database.models.validation_config_draft import (
    ValidationConfigDraft,
    ValidationConfigStatus,
)
from gtaf_factory.database.models.work_item_sequence import WorkItemSequence
from gtaf_factory.database.models.workflow import Workflow, WorkflowState, WorkflowStatus
from gtaf_factory.database.models.workflow_attachment import (
    AttachmentKind,
    AttachmentPurpose,
    WorkflowAttachment,
)

__all__ = [
    "MrFeedbackThread",
    "MrSyncState",
    "AgentExecution",
    "AgentExecutionStatus",
    "Approval",
    "ApprovalDecision",
    "ApprovalType",
    "Artefact",
    "ArtefactStatus",
    "ArtefactType",
    "AttachmentKind",
    "AttachmentPurpose",
    "AuditActorType",
    "AuditEvent",
    "AutomationSession",
    "AutomationState",
    "AutomationTask",
    "AutomationTaskState",
    "ClickUpLink",
    "AuditEventType",
    "Checkpoint",
    "CheckpointStatus",
    "LlmKeySource",
    "LocalCopy",
    "LocalCopyStatus",
    "LocalCopyVersion",
    "LocalVersionStatus",
    "RepoConnection",
    "RepoProfile",
    "SelfImproveFinding",
    "SelfImproveJob",
    "SelfImproveJobKind",
    "SelfImproveJobStatus",
    "SelfImproveVerdict",
    "StackProposal",
    "StackProposalStatus",
    "ValidationConfigDraft",
    "ValidationConfigStatus",
    "WorkItemSequence",
    "Workflow",
    "WorkflowAttachment",
    "WorkflowState",
    "WorkflowStatus",
]
