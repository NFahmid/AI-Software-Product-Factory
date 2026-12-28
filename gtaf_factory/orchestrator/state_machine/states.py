"""Re-export of the authoritative workflow-state enum.

`WorkflowState` is defined on the ORM model
(`gtaf_factory.database.models.workflow.WorkflowState`) because it is also the type of
the persisted `Workflow.current_state` column — see that module's docstring
for why one enum serves both the domain state machine and the database
column rather than maintaining two.

This module re-exports it so state-machine code can depend on
`gtaf_factory.orchestrator.state_machine` without importing from `gtaf_factory.database.models`
directly, keeping the state machine's public surface self-contained.
"""

from gtaf_factory.database.models.workflow import WorkflowState

__all__ = ["WorkflowState"]
