"""Post-workflow self-improving agent: evaluate a finished workflow, diagnose, propose, patch.

Exports load lazily: ``database.session`` loads the post-commit hook while the models are still
loading, so this package must not import its heavy modules up front.
"""

from __future__ import annotations

import importlib
from typing import Any

_EXPORTS: dict[str, str] = {
    "FactoryRepoSettings": "config",
    "SelfImproveSettings": "config",
    "load_factory_repo_settings": "config",
    "load_self_improve_settings": "config",
    "DiagnosisOutcome": "diagnose",
    "HybridTriggerDecision": "diagnose",
    "compute_hybrid_trigger": "diagnose",
    "diagnose_failed_evaluation": "diagnose",
    "mark_findings_decided": "diagnose",
    "EvaluationOutcome": "evaluate",
    "evaluate_workflow_on_local_repo": "evaluate",
    "extract_raw_problem_statement": "evaluate",
    "AppliedWorkflowChanges": "local_repo_sync",
    "LocalRepoEvaluationSession": "local_repo_sync",
    "LocalRepoSyncError": "local_repo_sync",
    "snapshot_working_tree_hashes": "local_repo_sync",
    "FactoryPatchError": "patcher",
    "SelfImprovementExecutionOutcome": "patcher",
    "execute_approved_improvement": "patcher",
    "FactoryPublishError": "publisher",
    "FactoryRepoPublisher": "publisher",
    "PublishedImprovementMR": "publisher",
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(f"{__name__}.{module}"), name)
    globals()[name] = value
    return value
