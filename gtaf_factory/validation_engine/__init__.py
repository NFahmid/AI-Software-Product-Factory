"""Configurable validation engine: runs a repository's own checks inside the sandbox.

Deterministic checks are the authority in the pipeline (FR-10, Decision 5): their
result can never be overridden by AI review. See ``docs/validation-engine.md``.
"""

from gtaf_factory.validation_engine.config import CheckConfig, ValidationConfig
from gtaf_factory.validation_engine.errors import ValidationConfigError
from gtaf_factory.validation_engine.gate import (
    BlockCode,
    GateDecision,
    GateOutcome,
    GatePolicy,
    evaluate_ci_gate,
)
from gtaf_factory.validation_engine.loader import load_validation_config, parse_validation_config
from gtaf_factory.validation_engine.models import (
    CheckKind,
    CheckResult,
    CheckStatus,
    CiFailureCategory,
    RunStatus,
    ValidationRunResult,
)
from gtaf_factory.validation_engine.runner import run_validation

__all__ = [
    "BlockCode",
    "CheckConfig",
    "CheckKind",
    "CheckResult",
    "CheckStatus",
    "CiFailureCategory",
    "GateDecision",
    "GateOutcome",
    "GatePolicy",
    "RunStatus",
    "ValidationConfig",
    "ValidationConfigError",
    "ValidationRunResult",
    "evaluate_ci_gate",
    "load_validation_config",
    "parse_validation_config",
    "run_validation",
]
