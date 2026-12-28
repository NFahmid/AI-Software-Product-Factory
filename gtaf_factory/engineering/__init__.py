"""Engineering pipeline: the trusted-side workflow around the sandboxed coding step.

``ControlledChangePipeline`` chains ``GitLabService``, ``DockerRunner`` and
``PolicyEngine`` in the intended order (clone, branch, sandboxed edit, integrity and path
checks, commit, push, diff, Draft MR). Only this trusted side ever holds credentials or
writes to git; the container only edits files. See ``docs/CODEBASE_GUIDE.md`` (Engineering).
"""

from gtaf_factory.engineering.controlled_change import ControlledChangePipeline, StepFailure
from gtaf_factory.engineering.guard import assert_disposable_project
from gtaf_factory.engineering.models import (
    ChangeSpec,
    ControlledChangeRequest,
    PipelineResult,
    StepRecord,
    compute_verdict,
)
from gtaf_factory.engineering.modifiers import ModifierPlan, build_modify_command, builtin_modifier

__all__ = [
    "ChangeSpec",
    "ControlledChangePipeline",
    "ControlledChangeRequest",
    "ModifierPlan",
    "PipelineResult",
    "StepFailure",
    "StepRecord",
    "assert_disposable_project",
    "build_modify_command",
    "builtin_modifier",
    "compute_verdict",
]
