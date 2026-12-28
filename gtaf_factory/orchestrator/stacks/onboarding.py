"""Stack onboarding: what a repository needs, whether the sandbox has it, and getting it there.

``StackOnboardingService`` is the one entry point the CLI (or any caller that can ask a person)
uses; it owns no decisions of its own:

* ``assess``: read the repository (a depth-1 clone), detect its stack, and plan what is missing;
* ``prepare``: draft the files for what is missing and store them as a proposal awaiting a person;
* ``verify``: after the person built the image, check that it works in the sandbox.

Approving and writing the files are ``StackProposalService``'s (decisions are a person's). Nothing
here builds an image, commits or pushes.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from gtaf_factory.agents.stack.agent import StackAgent
from gtaf_factory.agents.stack.detect import detect_stack
from gtaf_factory.database.models.stack_proposal import StackProposal
from gtaf_factory.database.models.validation_config_draft import ValidationConfigDraft
from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager
from gtaf_factory.orchestrator.repo_profile.service import GitLabForProfile
from gtaf_factory.orchestrator.stacks.drafting import Revision, StackDraftFailed, draft_stack
from gtaf_factory.orchestrator.stacks.service import StackProposalService
from gtaf_factory.orchestrator.stacks.verify import Verification, verify_check_list, verify_stack
from gtaf_factory.orchestrator.validation_configs.service import ValidationConfigService
from gtaf_factory.schemas.stack import StackManifest
from gtaf_factory.stacks import Registry, get_registry
from gtaf_factory.stacks.coverage import CoveragePlan, plan_coverage
from gtaf_factory.stacks.diagnose import failures_text


@dataclass(frozen=True, slots=True)
class StackAssessment:
    project_path: str
    base_branch: str
    manifest: StackManifest
    plan: CoveragePlan
    registry: Registry


class StackOnboardingService:
    def __init__(
        self,
        gitlab: GitLabForProfile,
        workspaces: WorkspaceManager,
        proposals: StackProposalService,
        agent: StackAgent | None,
        *,
        model: str | None = None,
    ) -> None:
        self._gitlab = gitlab
        self._workspaces = workspaces
        self._proposals = proposals
        self._agent = agent
        self._model = model

    def assess(self, workflow_id: uuid.UUID) -> StackAssessment:
        """Detect what the repository needs and plan what the sandbox lacks (no model)."""
        verification = self._gitlab.verify_repository(str(workflow_id))
        with self._workspaces.create(str(workflow_id), f"stack-{uuid.uuid4().hex[:12]}") as ws:
            clone = self._gitlab.clone_repository(ws, depth=1)
            manifest = detect_stack(clone.repo_path)
        registry = get_registry()
        return StackAssessment(
            project_path=verification.path_with_namespace,
            base_branch=verification.base_branch,
            manifest=manifest,
            plan=plan_coverage(manifest, registry),
            registry=registry,
        )

    def prepare(
        self,
        workflow_id: uuid.UUID,
        assessment: StackAssessment,
        *,
        profile_id: uuid.UUID | None = None,
        on_token: Callable[[str], None] | None = None,
        revision: Revision | None = None,
    ) -> StackProposal:
        """Draft the files for ``assessment.plan`` and store them for a person to decide.

        Raises ``StackDraftFailed`` when no acceptable draft comes out.
        """
        draft = draft_stack(
            manifest=assessment.manifest,
            plan=assessment.plan,
            registry=assessment.registry,
            agent=self._agent,
            model=self._model,
            on_token=on_token,
            revision=revision,
        )
        return self._proposals.propose(
            project_path=assessment.project_path,
            manifest=assessment.manifest,
            draft=draft,
            registry=assessment.registry,
            workflow_id=workflow_id,
            profile_id=profile_id,
        )

    def verify(
        self,
        workflow_id: uuid.UUID,
        proposal: StackProposal,
        *,
        docker: Any,
        runner: Any,
        install_runner: Any | None = None,
        on_line: Callable[[str], None] | None = None,
    ) -> Verification:
        """Run the proposal's built image against a fresh checkout and record the outcome."""
        registry = get_registry()
        bundle = registry.bundles[proposal.bundle_id]
        toolchains = [
            registry.toolchains[n]
            for n in bundle.toolchains
            if n in registry.toolchains and registry.toolchains[n].layer is not None
        ]
        manifest = StackManifest.model_validate(proposal.manifest)
        with self._workspaces.create(str(workflow_id), f"stack-{uuid.uuid4().hex[:12]}") as ws:
            clone = self._gitlab.clone_repository(ws, depth=1)
            outcome = verify_stack(
                bundle=bundle,
                toolchains=toolchains,
                manifest=manifest,
                workspace=clone.repo_path,
                docker=docker,
                runner=runner,
                install_runner=install_runner,
                on_line=on_line,
            )
        self._proposals.record_verification(
            proposal.proposal_id, outcome.to_dict(), ok=outcome.ok, workflow_id=workflow_id
        )
        return outcome

    def verify_check_list(
        self,
        workflow_id: uuid.UUID,
        draft: ValidationConfigDraft,
        configs: ValidationConfigService,
        *,
        docker: Any,
        runner: Any,
        install_runner: Any | None = None,
        on_line: Callable[[str], None] | None = None,
    ) -> Verification:
        """Run an approved CI check list once on a fresh checkout and record the outcome on it."""
        with self._workspaces.create(str(workflow_id), f"checks-{uuid.uuid4().hex[:12]}") as ws:
            clone = self._gitlab.clone_repository(ws, depth=1)
            outcome = verify_check_list(
                config_text=draft.content,
                workspace=clone.repo_path,
                docker=docker,
                runner=runner,
                install_runner=install_runner,
                default_image=get_registry().default_image(),
                on_line=on_line,
            )
        configs.record_verification(draft.draft_id, outcome.to_dict(), workflow_id=workflow_id)
        return outcome


def _why(row: StackProposal) -> str:
    return str((row.verification or {}).get("summary") or row.error_message or "it failed")


def revision_for(failed: StackProposal, earlier: Sequence[StackProposal] = ()) -> Revision:
    """What a proposal that failed verification tells the model: the toolchains it drafted (as
    JSON, in the answer format), each failed command with its own output (noise removed) and the
    usual cause and fix, and what earlier attempts already tried so it is not tried again.

    ``earlier``: the proposals for this repository that failed before this one, newest first.
    """
    import yaml

    drafted = [
        yaml.safe_load(text)
        for path, text in sorted(failed.files.items())
        if path.startswith("toolchains/")
    ]
    tools = sorted(
        {tool for spec in drafted if isinstance(spec, dict) for tool in spec.get("tools", [])}
    )
    verification = failed.verification or {}
    details = failures_text(verification, tools)
    reason = verification.get("summary") or failed.error_message or "it failed"
    history = [
        f"- attempt {number}: " + _why(row)
        for number, row in enumerate(reversed(list(earlier)), start=1)
    ]
    feedback = [
        "The image built from your toolchain was run in the sandbox and failed.",
        f"Summary: {reason}",
    ]
    if details:
        feedback.append("What failed, in order:\n" + details)
    if history:
        feedback.append(
            "Earlier attempts for this repository failed too; do not repeat a change that did not "
            "help:\n" + "\n".join(history)
        )
    feedback.append(
        "Revise the toolchain so that this works. Read the output above for the real cause "
        "before you change anything: a warning that does not stop the command (a missing console "
        "library, a deprecation) is not the cause. The sandbox runs checks with no network, as "
        "an unprivileged user, on a read-only root with noexec scratch folders; the install step "
        "is the only one with network, through a proxy that allows only the listed registries. "
        "Change only what the evidence points at."
    )
    return Revision(feedback="\n\n".join(feedback), previous=json.dumps({"toolchains": drafted}))


__all__ = ["StackAssessment", "StackDraftFailed", "StackOnboardingService", "revision_for"]
