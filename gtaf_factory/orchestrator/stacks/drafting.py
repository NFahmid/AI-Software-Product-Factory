"""Draft the files that give the sandbox a stack it lacks: the loop around the Stack Agent.

``draft_stack`` takes the coverage plan (``gtaf_factory.stacks.coverage``) and returns the proposal's files, or
raises ``StackDraftFailed``:

* ``compose``: every toolchain already exists, only a bundle that combines them is needed. The
  files are rendered, with no language model.
* ``draft``: the Stack Agent writes the missing toolchains. Each attempt is parsed strictly, then
  the proposal is checked as a whole registry (every rule of ``gtaf_factory.stacks.validate``, the Dockerfile
  render, the cross-file rules) without writing anything; whatever is wrong goes back to the model
  as feedback, for at most ``max_attempts`` attempts.

Nothing here writes to the factory repository or builds anything: the result is a proposal for a
person to approve (``gtaf_factory.stacks.proposal`` writes it after that).
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass, field

from gtaf_factory.agents.stack.agent import StackAgent
from gtaf_factory.agents.stack.parsing import StackParseError, parse_toolchains
from gtaf_factory.schemas.stack import StackManifest
from gtaf_factory.stacks.coverage import CoveragePlan
from gtaf_factory.stacks.proposal import ProposalError, build_files, check_proposal
from gtaf_factory.stacks.registry import Registry
from gtaf_factory.stacks.spec import BundleSpec, ToolchainSpec
from gtaf_factory.stacks.validate import Finding

MAX_ATTEMPTS = 5


@dataclass(frozen=True, slots=True)
class Revision:
    """A drafted toolchain that was built and failed in the sandbox: why, and what was drafted, so
    the model revises it instead of starting over."""

    feedback: str
    previous: str


class StackDraftFailed(Exception):  # noqa: N818 - the name states what it is
    """No acceptable proposal came out of the allowed attempts (or none can be made)."""

    def __init__(self, category: str, message: str, *, attempts: int = 0) -> None:
        super().__init__(message)
        self.category = category
        self.attempts = attempts


@dataclass(frozen=True, slots=True)
class StackDraft:
    plan: CoveragePlan
    bundle: BundleSpec
    #: The toolchains the proposal adds (empty when it only combines existing ones).
    new_toolchains: tuple[ToolchainSpec, ...]
    files: dict[str, str]
    findings: tuple[Finding, ...]
    attempts: int
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float | None = None
    model: str | None = None
    prompt_version: str | None = None
    #: Each attempt's refusal reasons, oldest first (kept for the audit trail).
    refusals: tuple[str, ...] = field(default_factory=tuple)

    @property
    def used_a_model(self) -> bool:
        return self.attempts > 0


def new_bundle(plan: CoveragePlan) -> BundleSpec:
    assert plan.new_bundle_id is not None and plan.new_image is not None
    return BundleSpec.model_validate(
        {
            "id": plan.new_bundle_id,
            "image": plan.new_image,
            "toolchains": list(plan.needed),
            "dockerfile": f"bundles/{plan.new_bundle_id}/Dockerfile",
            "build_script": f"bundles/{plan.new_bundle_id}/build_image.sh",
            "source": "rendered",
            "versions": dict(plan.versions),
        }
    )


def draft_stack(
    *,
    manifest: StackManifest,
    plan: CoveragePlan,
    registry: Registry,
    agent: StackAgent | None,
    model: str | None = None,
    max_attempts: int = MAX_ATTEMPTS,
    on_token: Callable[[str], None] | None = None,
    revision: Revision | None = None,
) -> StackDraft:
    if not plan.needs_new_files:
        raise ValueError(f"nothing to draft for a {plan.status} plan")
    default_image = registry.default_image()
    if default_image is None:
        raise StackDraftFailed("NO_DEFAULT_IMAGE", "the registry has no default sandbox image")
    bundle = new_bundle(plan)
    # A toolchain being (re)drafted is replaced, not combined with its earlier version.
    existing = [
        registry.toolchains[n]
        for n in plan.needed
        if n in registry.toolchains and n not in plan.missing
    ]

    if not plan.missing:  # compose: render only
        try:
            return _checked(
                plan, bundle, existing, write=(), default_image=default_image, registry=registry
            )
        except ProposalError as exc:
            raise StackDraftFailed("COMPOSE_FAILED", str(exc)) from None

    if agent is None:
        raise StackDraftFailed(
            "NO_MODEL", f"toolchains {list(plan.missing)} need drafting but no model is configured"
        )
    feedback = revision.feedback if revision is not None else None
    previous = revision.previous if revision is not None else None
    refusals: list[str] = []
    input_tokens = output_tokens = 0
    cost: float | None = None
    for attempt in range(1, max_attempts + 1):
        out = agent.draft(
            manifest,
            plan.missing,
            model=model,
            correction_feedback=feedback,
            previous_response=previous,
            on_token=on_token,
        )
        input_tokens += out.response.usage.input_tokens or 0
        output_tokens += out.response.usage.output_tokens or 0
        if out.response.estimated_cost_usd is not None:
            cost = (cost or 0.0) + out.response.estimated_cost_usd
        try:
            drafted = parse_toolchains(out.raw_content, plan.missing)
            draft = _checked(
                plan,
                bundle,
                [*existing, *drafted],
                write=[s.name for s in drafted],
                default_image=default_image,
                registry=registry,
            )
        except (StackParseError, ProposalError) as exc:
            refusals.append(str(exc))
            feedback, previous = str(exc), out.raw_content
            continue
        return StackDraft(
            plan=plan,
            bundle=draft.bundle,
            new_toolchains=draft.new_toolchains,
            files=draft.files,
            findings=draft.findings,
            attempts=attempt,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            estimated_cost_usd=cost,
            model=out.model,
            prompt_version=out.prompt_version,
            refusals=tuple(refusals),
        )
    raise StackDraftFailed(
        "DRAFT_REFUSED",
        f"the stack agent did not produce an acceptable proposal in {max_attempts} attempts; "
        f"the last problems were:\n{refusals[-1]}",
        attempts=max_attempts,
    )


def _checked(
    plan: CoveragePlan,
    bundle: BundleSpec,
    toolchains: list[ToolchainSpec],
    *,
    write: Collection[str],
    default_image: str,
    registry: Registry,
) -> StackDraft:
    names = set(write)
    # The registry renders a bundle's toolchains in the order the bundle lists them (the sorted
    # ``plan.needed``), so a drafted toolchain is not put after an existing one: the file written
    # would not be what the registry renders it to.
    toolchains = sorted(toolchains, key=lambda t: plan.needed.index(t.name))
    new = tuple(t for t in toolchains if t.name in names)
    try:
        files = build_files(bundle, toolchains, default_image, write=names)
        _, findings = check_proposal(registry.root, files)
    except ProposalError:
        raise
    except ValueError as exc:  # a render error: the toolchains cannot be combined
        raise ProposalError(str(exc)) from None
    return StackDraft(
        plan=plan,
        bundle=bundle,
        new_toolchains=new,
        files=files,
        findings=tuple(findings),
        attempts=0,
    )
