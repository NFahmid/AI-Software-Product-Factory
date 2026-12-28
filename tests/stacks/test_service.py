"""A stack proposal's life in the database: stored as a draft, approved or rejected by a person,
written only when approved and unchanged, verified or failed; each step audited."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.agents.stack.agent import StackAgent
from gtaf_factory.agents.stack.detect import detect_stack
from gtaf_factory.database.models.audit_event import AuditEvent
from gtaf_factory.database.models.stack_proposal import StackProposalStatus
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.orchestrator.stacks.drafting import draft_stack
from gtaf_factory.orchestrator.stacks.service import (
    StackProposalError,
    StackProposalService,
    files_hash,
)
from gtaf_factory.prompts.stack.v1 import EXAMPLE_TOOLCHAIN
from gtaf_factory.stacks import get_registry, load_registry
from gtaf_factory.stacks.coverage import plan_coverage
from tests.fakes.llm_provider import FakeLLMProvider


@pytest.fixture()
def sandbox(tmp_path: Path) -> Path:
    root = tmp_path / "sandbox"
    real = get_registry().root
    shutil.copytree(real / "toolchains", root / "toolchains")
    shutil.copytree(real / "bundles", root / "bundles")
    shutil.copytree(real / "flutter", root / "flutter")
    for name in ("Dockerfile", "build_image.sh"):
        shutil.copy(real / name, root / name)
    return root


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    (tmp_path / "repo" / "api").mkdir(parents=True)
    (tmp_path / "repo" / "api" / "go.mod").write_text(
        "module example.com/api\n\ngo 1.23\n", encoding="utf-8"
    )
    return tmp_path / "repo"


@pytest.fixture()
def workflow(db: Session) -> Workflow:
    row = Workflow(name="needs a stack", created_by="t")
    db.add(row)
    db.flush()
    return row


def make_draft(repo: Path, sandbox: Path):  # type: ignore[no-untyped-def]
    registry = load_registry(sandbox)
    manifest = detect_stack(repo)
    plan = plan_coverage(manifest, registry)
    llm = FakeLLMProvider(responses=[json.dumps({"toolchains": [EXAMPLE_TOOLCHAIN]})])
    draft = draft_stack(manifest=manifest, plan=plan, registry=registry, agent=StackAgent(llm))
    return manifest, registry, draft


def audit_names(db: Session, workflow: Workflow) -> list[str]:
    rows = db.scalars(
        select(AuditEvent)
        .where(AuditEvent.workflow_id == workflow.workflow_id)
        .order_by(AuditEvent.sequence)
    )
    return [str((r.event_metadata or {}).get("event")) for r in rows]


def propose(db: Session, repo: Path, sandbox: Path, workflow: Workflow | None = None):  # type: ignore[no-untyped-def]
    manifest, registry, draft = make_draft(repo, sandbox)
    service = StackProposalService(db, sandbox_root=sandbox)
    row = service.propose(
        project_path="group/app",
        manifest=manifest,
        draft=draft,
        registry=registry,
        workflow_id=workflow.workflow_id if workflow else None,
    )
    return service, row


def test_a_proposal_is_stored_as_a_draft_with_what_a_person_needs_to_decide(
    db: Session, repo: Path, sandbox: Path, workflow: Workflow
) -> None:
    service, row = propose(db, repo, sandbox, workflow)

    assert row.status is StackProposalStatus.DRAFT
    assert (row.bundle_id, row.image, row.needed, row.added) == (
        "go",
        "ai-factory-go:0.1.0",
        ["go"],
        ["go"],
    )
    assert "+++ b/sandbox/toolchains/go.yaml" in row.diff
    assert row.summary == {
        "image": ["ai-factory-go:0.1.0"],
        "executables": ["go", "gofmt"],
        "registries": ["proxy.golang.org", "sum.golang.org"],
        "languages": ["Go"],
    }
    assert row.files_hash == files_hash(row.files) and row.attempts == 1
    assert row.usage is not None and row.usage["prompt_version"] == "stack/2"
    assert row.manifest["toolchains"] == ["go"]
    assert service.open_for("group/app") is not None
    assert audit_names(db, workflow) == ["stack_proposed"]
    assert not (sandbox / "toolchains" / "go.yaml").exists()  # nothing written yet


def test_nothing_is_written_until_a_person_approves(db: Session, repo: Path, sandbox: Path) -> None:
    service, row = propose(db, repo, sandbox)

    with pytest.raises(StackProposalError, match="only an approved proposal"):
        service.apply(row.proposal_id)

    assert not (sandbox / "bundles" / "go").exists()


def test_approval_needs_a_name_and_applies_once(db: Session, repo: Path, sandbox: Path) -> None:
    service, row = propose(db, repo, sandbox)

    with pytest.raises(StackProposalError, match="who decided"):
        service.decide(row.proposal_id, approve=True, by="  ")
    service.decide(row.proposal_id, approve=True, by="alex@example.com")
    assert row.status is StackProposalStatus.APPROVED and row.decided_by == "alex@example.com"
    with pytest.raises(StackProposalError, match="already approved"):
        service.decide(row.proposal_id, approve=False, by="someone")


def test_an_approved_proposal_is_written_and_the_registry_knows_the_stack(
    db: Session, repo: Path, sandbox: Path, workflow: Workflow
) -> None:
    service, row = propose(db, repo, sandbox, workflow)
    service.decide(row.proposal_id, approve=True, by="alex@example.com")

    changes = service.apply(row.proposal_id)

    assert {c.status for c in changes} == {"new"} and row.status is StackProposalStatus.APPLIED
    assert row.applied_at is not None
    assert "Go" in load_registry(sandbox).languages()
    assert (sandbox / "bundles" / "go" / "build_image.sh").is_file()
    assert audit_names(db, workflow) == [
        "stack_proposed",
        "stack_proposal_approved",
        "stack_applied",
    ]
    assert service.open_for("group/app") is row  # written, not yet verified


def test_a_rejected_proposal_writes_nothing_and_is_not_open(
    db: Session, repo: Path, sandbox: Path, workflow: Workflow
) -> None:
    service, row = propose(db, repo, sandbox, workflow)

    service.decide(row.proposal_id, approve=False, by="alex@example.com")

    assert row.status is StackProposalStatus.REJECTED
    assert service.open_for("group/app") is None
    assert not (sandbox / "toolchains" / "go.yaml").exists()
    assert audit_names(db, workflow)[-1] == "stack_proposal_rejected"
    with pytest.raises(StackProposalError, match="only an approved proposal"):
        service.apply(row.proposal_id)


def test_files_changed_after_approval_are_refused(db: Session, repo: Path, sandbox: Path) -> None:
    service, row = propose(db, repo, sandbox)
    service.decide(row.proposal_id, approve=True, by="alex@example.com")
    tampered = dict(row.files)
    tampered["bundles/go/Dockerfile"] += "RUN echo tampered\n"
    row.files = tampered  # what a bad write to the table would do

    with pytest.raises(StackProposalError, match="no longer match"):
        service.apply(row.proposal_id)

    assert not (sandbox / "bundles" / "go").exists()


def test_a_write_over_a_different_existing_file_ends_failed_and_leaves_the_rest(
    db: Session, repo: Path, sandbox: Path, workflow: Workflow
) -> None:
    from gtaf_factory.stacks.proposal import dump_yaml
    from tests.stacks.test_proposal import go_toolchain

    service, row = propose(db, repo, sandbox, workflow)
    service.decide(row.proposal_id, approve=True, by="alex@example.com")
    # a different Go toolchain appeared in the meantime: the approved files would replace it
    other = dump_yaml(go_toolchain(description="somebody else's Go"))
    (sandbox / "toolchains" / "go.yaml").write_text(other, encoding="utf-8")

    with pytest.raises(StackProposalError, match="was not approved"):
        service.apply(row.proposal_id)

    assert not (sandbox / "bundles" / "go").exists()

    assert row.status is StackProposalStatus.FAILED and row.error_message
    assert audit_names(db, workflow)[-1] == "stack_apply_failed"


def test_verification_ends_verified_or_failed_and_a_failed_one_can_be_retried(
    db: Session, repo: Path, sandbox: Path, workflow: Workflow
) -> None:
    service, row = propose(db, repo, sandbox, workflow)
    with pytest.raises(StackProposalError, match="only a written proposal"):
        service.record_verification(row.proposal_id, {"summary": "x"}, ok=True)
    service.decide(row.proposal_id, approve=True, by="alex@example.com")
    service.apply(row.proposal_id)

    service.record_verification(row.proposal_id, {"summary": "go: not found"}, ok=False)
    assert row.status is StackProposalStatus.FAILED and "go: not found" in (row.error_message or "")
    # still open: its stack is in the registry, so it must be verified or revised, never forgotten
    assert service.open_for("group/app") is row

    service.record_verification(row.proposal_id, {"summary": "all checks ran"}, ok=True)
    assert row.status is StackProposalStatus.VERIFIED and row.error_message is None
    assert row.verified_at is not None
    assert audit_names(db, workflow)[-2:] == ["stack_verification_failed", "stack_verified"]


def test_a_proposal_outside_a_workflow_is_not_audited(
    db: Session, repo: Path, sandbox: Path
) -> None:
    service, row = propose(db, repo, sandbox)

    service.decide(row.proposal_id, approve=False, by="alex@example.com")

    assert (
        db.scalars(
            select(AuditEvent).where(
                AuditEvent.event_metadata["proposal_id"].astext == str(row.proposal_id)
            )
        ).all()
        == []
    )


def revise(db: Session, repo: Path, sandbox: Path, description: str):  # type: ignore[no-untyped-def]
    """A revision of the Go toolchain, as the gate asks for one after a failed verification."""
    from gtaf_factory.stacks.coverage import CoveragePlan

    revised = json.loads(json.dumps(EXAMPLE_TOOLCHAIN))
    revised["description"] = description
    registry = load_registry(sandbox)
    manifest = detect_stack(repo)
    plan = CoveragePlan(
        "draft", ("go",), missing=("go",), new_bundle_id="go", new_image="ai-factory-go:0.1.0"
    )
    llm = FakeLLMProvider(responses=[json.dumps({"toolchains": [revised]})])
    draft = draft_stack(manifest=manifest, plan=plan, registry=registry, agent=StackAgent(llm))
    service = StackProposalService(db, sandbox_root=sandbox)
    row = service.propose(
        project_path="group/app", manifest=manifest, draft=draft, registry=registry
    )
    service.decide(row.proposal_id, approve=True, by="alex@example.com")
    return service, row


def test_a_revision_may_replace_generated_files_a_newer_renderer_rewrote(
    db: Session, repo: Path, sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Found by a real run: after the renderer improved and ``gtaf_factory.stacks.regenerate`` rewrote the
    Dockerfile, a revision could not replace it, because it no longer matched what the earlier
    proposal had stored. Generated files are derived, so the registry load is the guard."""
    import gtaf_factory.stacks.proposal as proposal_module
    import gtaf_factory.stacks.regenerate as regenerate_module
    import gtaf_factory.stacks.registry as registry_module
    from gtaf_factory.stacks.regenerate import regenerate

    service, first = propose(db, repo, sandbox)
    service.decide(first.proposal_id, approve=True, by="alex@example.com")
    service.apply(first.proposal_id)

    real = registry_module.render_dockerfile

    def newer(bundle, toolchains, default_image):  # type: ignore[no-untyped-def]
        return real(bundle, toolchains, default_image) + "# renderer v2\n"

    for module in (registry_module, proposal_module, regenerate_module):
        monkeypatch.setattr(module, "render_dockerfile", newer)
    rewritten = regenerate(sandbox)
    assert {"bundles/go/Dockerfile", "bundles/node-npm/Dockerfile"} <= set(rewritten)

    service, second = revise(db, repo, sandbox, "Go, revised")
    changes = service.apply(second.proposal_id)

    assert {c.path: c.status for c in changes}["toolchains/go.yaml"] == "modified"
    assert "Go, revised" in (sandbox / "toolchains" / "go.yaml").read_text("utf-8")
    assert "renderer v2" in (sandbox / "bundles" / "go" / "Dockerfile").read_text("utf-8")


def test_a_toolchain_file_somebody_edited_is_not_replaced_by_a_revision(
    db: Session, repo: Path, sandbox: Path
) -> None:
    service, first = propose(db, repo, sandbox)
    service.decide(first.proposal_id, approve=True, by="alex@example.com")
    service.apply(first.proposal_id)
    service.record_verification(first.proposal_id, {"summary": "works"}, ok=True)
    path = sandbox / "toolchains" / "go.yaml"
    path.write_text(path.read_text("utf-8").replace("Go toolchain", "Go, by hand"), "utf-8")

    service, second = revise(db, repo, sandbox, "Go, revised")

    with pytest.raises(StackProposalError, match="was not approved"):
        service.apply(second.proposal_id)
    assert "by hand" in path.read_text("utf-8")


def test_an_unverified_stack_that_was_corrected_by_hand_can_still_be_revised(
    db: Session, repo: Path, sandbox: Path
) -> None:
    """Found by a real run: a hand-corrected, never-verified stack could be neither verified nor
    revised ("already exists and differs"), so the workflow was stuck for good."""
    service, first = propose(db, repo, sandbox)
    service.decide(first.proposal_id, approve=True, by="alex@example.com")
    service.apply(first.proposal_id)
    path = sandbox / "toolchains" / "go.yaml"
    path.write_text(path.read_text("utf-8").replace("Go toolchain", "Go, by hand"), "utf-8")
    assert service.unverified("group/app") is not None

    service, second = revise(db, repo, sandbox, "Go, revised")
    service.apply(second.proposal_id)

    assert "Go, revised" in path.read_text("utf-8")


def test_a_pending_revision_is_retired_when_the_stack_on_disk_is_checked_first(
    db: Session, repo: Path, sandbox: Path
) -> None:
    service, first = propose(db, repo, sandbox)
    service.decide(first.proposal_id, approve=True, by="alex@example.com")
    service.apply(first.proposal_id)
    service, second = revise(db, repo, sandbox, "Go, revised")

    service.supersede(second, "checked as it is")
    service.record_verification(first.proposal_id, {"summary": "works"}, ok=True)

    assert second.status is StackProposalStatus.REJECTED
    assert service.open_for("group/app") is None
    assert service.unverified("group/app") is None
