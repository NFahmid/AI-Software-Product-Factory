"""Engineering context assembly (DB-facing half; the pure half is ``gtaf_factory.agents.engineer.context``)."""

from gtaf_factory.orchestrator.engineer.assembler import (
    ALLOWED_STATES,
    EngineeringContextAssembler,
    assemble_coding_task,
)
from gtaf_factory.orchestrator.engineer.exceptions import (
    ArtefactMismatchError,
    DesignNotReadyError,
    EngineerContextError,
    InvalidArtefactError,
    StoryNotApprovedError,
    WorkflowNotReadyError,
)
from gtaf_factory.orchestrator.engineer.failure_handler import handle_failure
from gtaf_factory.orchestrator.engineer.resume import (
    ResumeOverride,
    ResumeRefusedError,
    detect_stale_run,
    prepare_resume,
    resume_engineering,
)
from gtaf_factory.orchestrator.engineer.run import (
    EngineeringDeps,
    RunFailure,
    new_run_id,
    run_engineering,
)
from gtaf_factory.orchestrator.engineer.run_models import (
    EngineeringRunOptions,
    EngineeringRunResult,
    EngineeringSettings,
    RepositoryConfig,
)

__all__ = [
    "ALLOWED_STATES",
    "ArtefactMismatchError",
    "DesignNotReadyError",
    "EngineerContextError",
    "EngineeringContextAssembler",
    "EngineeringDeps",
    "EngineeringRunOptions",
    "EngineeringRunResult",
    "EngineeringSettings",
    "InvalidArtefactError",
    "RepositoryConfig",
    "ResumeOverride",
    "ResumeRefusedError",
    "RunFailure",
    "StoryNotApprovedError",
    "WorkflowNotReadyError",
    "assemble_coding_task",
    "detect_stale_run",
    "handle_failure",
    "new_run_id",
    "prepare_resume",
    "resume_engineering",
    "run_engineering",
]
