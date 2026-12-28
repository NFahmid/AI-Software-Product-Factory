"""How independent the Reviewer is from the Engineering run it reviews (RQ4), and the policy on it.

The question RQ4 asks is whether review by a different model catches more than review by the
same one. For that to be measurable later, every review records which model reviewed and which
wrote the code, and a configurable policy decides what happens when they are the same:

* ``require_different``: refuse to review (the default; fail closed, like the rest of the
  pipeline). A review by the model that wrote the code is not independent, so it is not run.
  When the Engineering side cannot be established it is refused too: independence that cannot be
  shown is not assumed.
* ``prefer_different``: review anyway, log a warning and record it.
* ``allow_same``: no check; for local development and the same-model baseline of RQ4.

The Engineering side is read from the Engineering run's own ``AgentExecution`` (provider and model
as recorded when it ran), never from the current configuration, which may have changed since.

"Same model" compares the model name only, case-insensitively, after removing a routing-provider
prefix (``openrouter/x`` is ``x``) and a variant suffix (``x:free`` is ``x``): the same weights
behind another provider are still the same model. "Same provider" compares the provider names.
Names are compared as the providers report them; two spellings of one model that this does not
normalise are reported as different.
"""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.database.models.agent_execution import AgentExecution
from gtaf_factory.database.models.artefact import Artefact


class IndependencePolicy(enum.StrEnum):
    REQUIRE_DIFFERENT = "require_different"
    PREFER_DIFFERENT = "prefer_different"
    ALLOW_SAME = "allow_same"


@dataclass(frozen=True, slots=True)
class ModelIdentity:
    """A provider and model as recorded; either is None when unknown."""

    provider: str | None
    model: str | None

    @property
    def known(self) -> bool:
        return bool(self.model)


def normalize_model(provider: str | None, model: str | None) -> str | None:
    """The model name used for comparison (see the module docstring)."""
    if not model or not model.strip():
        return None
    name = model.strip().lower()
    prefix = (provider or "").strip().lower()
    if prefix and name.startswith(prefix + "/"):
        name = name[len(prefix) + 1 :]
    return name.split(":", 1)[0] or None


def _provider(value: str | None) -> str | None:
    return value.strip().lower() if value and value.strip() else None


@dataclass(frozen=True, slots=True)
class IndependenceAssessment:
    policy: IndependencePolicy
    reviewer: ModelIdentity
    engineering: ModelIdentity
    same_model: bool | None  # None: the Engineering model is unknown
    same_provider: bool | None

    @property
    def provably_different(self) -> bool:
        return self.same_model is False

    @property
    def violation(self) -> bool:
        """The policy forbids this review: same model, or independence cannot be shown."""
        return self.policy is IndependencePolicy.REQUIRE_DIFFERENT and not self.provably_different

    @property
    def warning(self) -> bool:
        """The review runs, but is not known to be independent (``prefer_different``)."""
        return self.policy is IndependencePolicy.PREFER_DIFFERENT and not self.provably_different

    @property
    def reason(self) -> str:
        r, e = self.reviewer, self.engineering
        if self.same_model is None:
            return (
                "the Engineering run's model is not recorded, so the Reviewer's independence "
                f"cannot be shown (reviewer {r.provider}/{r.model})"
            )
        if self.same_model:
            return (
                f"the Reviewer ({r.provider}/{r.model}) is the same model as the Engineering run "
                f"({e.provider}/{e.model})"
            )
        return (
            f"the Reviewer ({r.provider}/{r.model}) differs from the Engineering run "
            f"({e.provider}/{e.model})"
        )

    def to_record(self) -> dict[str, Any]:
        """The ``independence`` block stored on the review artefact and the execution."""
        return {
            "policy": self.policy.value,
            "reviewer_provider": self.reviewer.provider or "unknown",
            "reviewer_model": self.reviewer.model or "unknown",
            "engineering_provider": self.engineering.provider,
            "engineering_model": self.engineering.model,
            "same_provider": self.same_provider,
            "same_model": self.same_model,
        }


def assess_independence(
    policy: IndependencePolicy | str, reviewer: ModelIdentity, engineering: ModelIdentity
) -> IndependenceAssessment:
    """Compare the two identities under ``policy`` (pure; no I/O)."""
    reviewer_model = normalize_model(reviewer.provider, reviewer.model)
    engineering_model = normalize_model(engineering.provider, engineering.model)
    same_model = None if engineering_model is None else reviewer_model == engineering_model
    reviewer_provider, engineering_provider = (
        _provider(reviewer.provider),
        _provider(engineering.provider),
    )
    same_provider = (
        None
        if reviewer_provider is None or engineering_provider is None
        else reviewer_provider == engineering_provider
    )
    return IndependenceAssessment(
        policy=IndependencePolicy(policy),
        reviewer=reviewer,
        engineering=engineering,
        same_model=same_model,
        same_provider=same_provider,
    )


def engineering_identity(db: Session, engineering_run: Artefact) -> ModelIdentity:
    """Provider and model of the execution that produced ``engineering_run``.

    Found through the run artefact's ``execution_id``, else the execution id the run recorded in
    its own traceability. Unknown (both None) when neither leads to an execution.
    """
    execution = _execution_of(db, engineering_run)
    if execution is None:
        return ModelIdentity(None, None)
    return ModelIdentity(execution.provider, execution.model)


def _execution_of(db: Session, run: Artefact) -> AgentExecution | None:
    candidates: list[Any] = [run.execution_id]
    trace = run.content.get("traceability")
    if isinstance(trace, dict):
        candidates.append(trace.get("agent_execution_id"))
    for raw in candidates:
        if raw is None:
            continue
        try:
            execution = db.get(AgentExecution, uuid.UUID(str(raw)))
        except ValueError:
            continue
        if execution is not None and execution.workflow_id == run.workflow_id:
            return execution
    return None
