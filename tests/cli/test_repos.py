"""Choosing the target repository and connecting another one, on the real screens.

Scripted keystrokes drive the real prompter; the GitLab check is a fake verifier; the database is a
rolled-back transaction. What matters: tokens are read hidden, never printed, never kept in any
history, never written to the database; nothing is stored unless the check passed; a workflow stays
on its repository.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime

import pytest
from prompt_toolkit.history import History
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.screens.new_workflow import quick_workflow
from gtaf_factory.cli.screens.repos import (
    choose_target,
    connect_repository,
    ensure_workflow_credentials,
)
from gtaf_factory.cli.target import SessionTargets
from gtaf_factory.database.config import Settings
from gtaf_factory.database.models.repo_connection import RepoConnection
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.factory_common.redaction import default_redactor
from gtaf_factory.factory_common.secret_store import (
    KeyringSecretStore,
    MemorySecretStore,
    SecretKind,
)
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.errors import PermissionDeniedError
from gtaf_factory.integrations.gitlab.models import RepositoryVerification
from gtaf_factory.orchestrator.engineer.run_models import EngineeringSettings
from gtaf_factory.orchestrator.repo_connections.service import RepoConnectionService
from tests.cli.support import ENTER
from tests.repo_connections.test_secret_store import DictKeyring

TOKEN = "glpat-" + "wizard-token-0123456789"


def verification(project_id: int = 7, path: str = "team/app") -> RepositoryVerification:
    return RepositoryVerification(
        project_id=project_id,
        path_with_namespace=path,
        default_branch="main",
        base_branch="main",
        base_branch_protected=True,
        protection_source="branch_api",
        gitlab_protected_branches=["main"],
        protected_branches=["main"],
        write_access_level=30,
        mr_access_level=30,
        elevated_access_allowed=False,
        verified_at=datetime(2026, 10, 11, tzinfo=UTC),
    )


class Verifier:
    def __init__(self, *results: RepositoryVerification | Exception) -> None:
        self.results = list(results) or [verification()]
        self.calls = 0

    def __call__(self, settings: GitLabSettings) -> RepositoryVerification:
        result = self.results[min(self.calls, len(self.results) - 1)]
        self.calls += 1
        if isinstance(result, Exception):
            raise result
        return result


def base_gitlab() -> GitLabSettings:
    return GitLabSettings(  # type: ignore[call-arg]
        _env_file=None,
        gitlab_url="https://gitlab.example.com",
        gitlab_target_project="default/repo",
        gitlab_base_branch="main",
    )


def targets_for(store: object, verifier: Verifier) -> SessionTargets:
    return SessionTargets(
        lambda db: RepoConnectionService(db, store, verifier=verifier),  # type: ignore[arg-type]
        base_gitlab=base_gitlab,
        base_engineering=lambda: EngineeringSettings(  # type: ignore[call-arg]
            _env_file=None, engineering_allowed_projects="default/repo"
        ),
        base_app=Settings(_env_file=None),  # type: ignore[call-arg]
    )


# Prompts of the wizard, in order: repository link, base branch, name, author name, author email,
# read token (hidden), same token for all?, use .env LLM key?, allow push?, then save/continue.
LINK = "https://gitlab.example.com/team/app"
WIZARD = [LINK + ENTER, ENTER, ENTER, ENTER, ENTER, TOKEN + ENTER, "y" + ENTER, ENTER]


def history_strings(ctx: CliContext) -> list[str]:
    history: History = ctx.prompter._history  # type: ignore[attr-defined]  # noqa: SLF001
    return list(history.get_strings())


@pytest.fixture(autouse=True)
def _clean_redactor() -> object:
    yield
    default_redactor.clear()


def test_connect_saves_a_verified_connection_and_keeps_tokens_out_of_sight(
    make_ctx: Callable[..., CliContext], db: Session, terminal: object
) -> None:
    backend = DictKeyring()
    targets = targets_for(KeyringSecretStore(backend), Verifier())
    ctx = make_ctx(*WIZARD, "y" + ENTER, "y" + ENTER, targets=targets)

    chosen = connect_repository(ctx)

    assert chosen is not None and chosen.project_path == "team/app" and chosen.allowed
    assert targets.target == chosen
    row = db.scalars(select(RepoConnection)).one()
    stored = {v for v in backend.values.values()}
    assert stored == {TOKEN}  # read = write = MR, all in the OS store
    dumped = db.execute(text("select row_to_json(c)::text from repo_connections c")).scalar_one()
    assert TOKEN not in dumped
    assert TOKEN not in terminal.output  # type: ignore[attr-defined]
    assert all(TOKEN not in s for s in history_strings(ctx))
    assert row.gitlab_project_id == 7


def test_a_failed_check_stores_nothing(
    make_ctx: Callable[..., CliContext], db: Session, terminal: object
) -> None:
    backend = DictKeyring()
    targets = targets_for(
        KeyringSecretStore(backend), Verifier(PermissionDeniedError("write token: 403"))
    )
    ctx = make_ctx(*WIZARD, targets=targets)

    assert connect_repository(ctx) is None

    assert db.scalars(select(RepoConnection)).all() == []
    assert backend.values == {}
    assert targets.target.is_default
    assert "Nothing was saved" in terminal.output  # type: ignore[attr-defined]


def test_without_a_secure_store_tokens_live_only_in_this_session(
    make_ctx: Callable[..., CliContext], db: Session
) -> None:
    store = MemorySecretStore()
    targets = targets_for(store, Verifier())
    # allow push: no; continue with session-only tokens: yes (default)
    ctx = make_ctx(*WIZARD, "n" + ENTER, ENTER, targets=targets)

    chosen = connect_repository(ctx)

    assert chosen is not None and not chosen.allowed
    with ctx.session() as session:
        assert targets.credentials_for(session, chosen) is not None


def test_new_workflows_are_bound_to_the_session_target(
    make_ctx: Callable[..., CliContext], db: Session
) -> None:
    targets = targets_for(MemorySecretStore(), Verifier())
    ctx = make_ctx(*WIZARD, "y" + ENTER, ENTER, targets=targets)
    chosen = connect_repository(ctx)
    assert chosen is not None

    workflow_id = quick_workflow(ctx, "Readers want to delete a planned session by its id.")

    assert workflow_id is not None
    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None and workflow.repo_connection_id == chosen.connection_id
    with ctx.session() as session:
        resolved = targets.for_workflow(session, workflow_id)
    assert resolved.gitlab.gitlab_target_project == "team/app"
    assert resolved.gitlab.gitlab_read_token.get_secret_value() == TOKEN
    assert "team/app" in resolved.engineering.allowed_projects


def test_a_workflow_on_the_env_repository_ignores_the_session_target(
    make_ctx: Callable[..., CliContext], db: Session
) -> None:
    targets = targets_for(MemorySecretStore(), Verifier())
    plain = make_ctx(targets=targets)
    workflow_id = quick_workflow(plain, "A problem on the default repository.")
    assert workflow_id is not None
    ctx = make_ctx(*WIZARD, "y" + ENTER, ENTER, targets=targets)
    connect_repository(ctx)

    with ctx.session() as session:
        resolved = targets.for_workflow(session, workflow_id)
    assert resolved.target.is_default
    assert resolved.gitlab.gitlab_target_project == "default/repo"


def test_missing_tokens_are_asked_again_and_must_open_the_same_project(
    make_ctx: Callable[..., CliContext], db: Session, terminal: object
) -> None:
    store = MemorySecretStore()
    verifier = Verifier(verification(), verification(project_id=999, path="evil/other"))
    targets = targets_for(store, verifier)
    ctx = make_ctx(*WIZARD, "y" + ENTER, ENTER, targets=targets)
    chosen = connect_repository(ctx)
    assert chosen is not None and chosen.connection_id is not None
    workflow_id = quick_workflow(ctx, "A problem on the connected repository.")
    assert workflow_id is not None
    # A new session: nothing typed yet, nothing in the store.
    fresh = targets_for(store, verifier)
    store.delete(chosen.connection_id, SecretKind.GITLAB_READ)
    retry = make_ctx(TOKEN + ENTER, "y" + ENTER, ENTER, targets=fresh)

    assert ensure_workflow_credentials(retry, workflow_id) is False
    assert "refusing them" in terminal.output  # type: ignore[attr-defined]


def test_repo_option_selects_a_saved_connection_by_name(
    make_ctx: Callable[..., CliContext], db: Session
) -> None:
    store = MemorySecretStore()
    targets = targets_for(store, Verifier())
    ctx = make_ctx(*WIZARD, "y" + ENTER, ENTER, targets=targets)
    chosen = connect_repository(ctx)
    assert chosen is not None
    targets.use_default()

    choose_target(make_ctx(targets=targets), requested="app")

    assert targets.target.connection_id == chosen.connection_id


def test_unknown_repo_option_is_an_error(make_ctx: Callable[..., CliContext]) -> None:
    from gtaf_factory.orchestrator.repo_connections.service import RepoConnectionError

    targets = targets_for(MemorySecretStore(), Verifier())
    with pytest.raises(RepoConnectionError):
        choose_target(make_ctx(targets=targets), requested=str(uuid.uuid4()))


def test_a_generated_ci_check_list_needs_a_persons_approval_before_delivery(
    make_ctx: Callable[..., CliContext], db: Session, terminal: object
) -> None:
    from gtaf_factory.cli.gates import ci_checks_gate
    from gtaf_factory.database.models.validation_config_draft import ValidationConfigStatus
    from gtaf_factory.orchestrator.validation_configs.service import ValidationConfigService
    from gtaf_factory.schemas.repo_profile import CommandHint

    targets = targets_for(MemorySecretStore(), Verifier())
    ctx = make_ctx(*WIZARD, "y" + ENTER, ENTER, targets=targets)
    assert connect_repository(ctx) is not None
    workflow_id = quick_workflow(ctx, "A problem on a repository without a CI check list.")
    assert workflow_id is not None
    draft = ValidationConfigService(db).ensure_draft(
        "team/app",
        [CommandHint(kind="test", command="pytest -q", source="AGENTS.md")],
        workflow_id=workflow_id,
        profile_id=None,
    )
    assert draft is not None
    db.commit()  # a savepoint: the test transaction is still rolled back at the end

    assert ci_checks_gate(make_ctx("3", targets=targets), workflow_id) is False  # later
    assert ValidationConfigService(db).pending("team/app") is not None
    assert "pytest -q" in terminal.output  # type: ignore[attr-defined]

    assert ci_checks_gate(make_ctx("1", targets=targets), workflow_id) is True  # approve
    latest = ValidationConfigService(db).latest("team/app")
    assert latest is not None and latest.status is ValidationConfigStatus.APPROVED
    assert latest.decided_by == "Test Human"
    assert ci_checks_gate(make_ctx(targets=targets), workflow_id) is True  # no question again


def test_with_automatic_setup_the_generated_check_list_is_approved_without_a_question(
    make_ctx: Callable[..., CliContext], db: Session, terminal: object
) -> None:
    from gtaf_factory.cli.gates import ci_checks_gate
    from gtaf_factory.database.config import settings as app_settings
    from gtaf_factory.database.models.validation_config_draft import ValidationConfigStatus
    from gtaf_factory.orchestrator.validation_configs.service import ValidationConfigService
    from gtaf_factory.schemas.repo_profile import CommandHint

    targets = targets_for(MemorySecretStore(), Verifier())
    ctx = make_ctx(*WIZARD, "y" + ENTER, ENTER, targets=targets)
    assert connect_repository(ctx) is not None
    workflow_id = quick_workflow(ctx, "A problem on a repository without a CI check list.")
    assert workflow_id is not None
    assert ValidationConfigService(db).ensure_draft(
        "team/app",
        [CommandHint(kind="test", command="pytest -q", source="AGENTS.md")],
        workflow_id=workflow_id,
        profile_id=None,
    )
    db.commit()
    auto = app_settings.model_copy(update={"environment_auto_setup": True})

    # No keys at all: nothing is asked.
    assert ci_checks_gate(make_ctx(targets=targets, settings=auto), workflow_id) is True

    latest = ValidationConfigService(db).latest("team/app")
    assert latest is not None and latest.status is ValidationConfigStatus.APPROVED
    assert latest.decided_by == "auto:environment-setup (for Test Human)"
    out = " ".join(terminal.output.split())  # type: ignore[attr-defined]
    assert "pytest -q" in out and "approved automatically" in out


ENV_TOKEN = "glpat-" + "env-bot-token-0123456789"


def targets_with_env_tokens(store: object, verifier: Verifier, *, url: str) -> SessionTargets:
    def env_gitlab() -> GitLabSettings:
        return GitLabSettings(  # type: ignore[call-arg]
            _env_file=None,
            gitlab_url=url,
            gitlab_target_project="default/repo",
            gitlab_base_branch="main",
            gitlab_read_token=SecretStr(ENV_TOKEN),
            gitlab_write_token=SecretStr(ENV_TOKEN),
            gitlab_mr_token=SecretStr(ENV_TOKEN),
        )

    targets = targets_for(store, verifier)
    targets._base_gitlab = env_gitlab  # noqa: SLF001
    return targets


# Repository link, base branch, name, author name, author email; then the credential questions.
def _wizard_head(link: str = LINK) -> list[str]:
    return [link + ENTER, ENTER, ENTER, ENTER, ENTER]


def test_the_env_bot_can_be_reused_without_typing_tokens(
    make_ctx: Callable[..., CliContext], db: Session, terminal: object
) -> None:
    backend = DictKeyring()
    targets = targets_with_env_tokens(
        KeyringSecretStore(backend), Verifier(), url="https://gitlab.example.com"
    )
    # reuse the .env bot: yes; .env language-model key: yes; allow push: yes; save tokens: yes
    ctx = make_ctx(*_wizard_head(), ENTER, ENTER, "y" + ENTER, "y" + ENTER, targets=targets)

    chosen = connect_repository(ctx)

    assert chosen is not None and chosen.allowed
    assert {v for v in backend.values.values()} == {ENV_TOKEN}
    output = terminal.output  # type: ignore[attr-defined]
    assert ENV_TOKEN not in output
    assert "it will be listed at start-up" in output
    assert db.scalars(select(RepoConnection)).one().project_path == "team/app"


def test_the_env_bot_is_not_offered_for_another_gitlab_server(
    make_ctx: Callable[..., CliContext], db: Session, terminal: object
) -> None:
    targets = targets_with_env_tokens(
        MemorySecretStore(), Verifier(), url="https://gitlab.example.com"
    )
    # Other server: no "reuse" question, so the usual token prompts follow.
    ctx = make_ctx(
        *_wizard_head("https://other.example.org/team/app"),
        TOKEN + ENTER,
        "y" + ENTER,
        ENTER,
        "y" + ENTER,
        ENTER,
        targets=targets,
    )

    chosen = connect_repository(ctx)

    assert chosen is not None
    assert "Use the bot account from .env" not in terminal.output  # type: ignore[attr-defined]


def test_a_pasted_repository_link_is_split_into_server_and_project() -> None:
    from gtaf_factory.cli.screens.repos import _split_repo_link as split

    default = "https://gitlab.com"
    assert split("https://gitlab.com/a/b/c.git", default) == ("https://gitlab.com", "a/b/c")
    assert split("https://gitlab.com/a/b/-/tree/main", default) == ("https://gitlab.com", "a/b")
    assert split("https://gitlab.com", default) == ("https://gitlab.com", "")
    assert split("a/b", default) == ("https://gitlab.com", "a/b")
    assert split("", default) == ("", "")


def test_a_project_not_found_explains_the_two_usual_causes(
    make_ctx: Callable[..., CliContext], db: Session, terminal: object
) -> None:
    from gtaf_factory.integrations.gitlab.errors import RepositoryNotFoundError

    targets = targets_for(
        MemorySecretStore(), Verifier(RepositoryNotFoundError("GitLab resource not found"))
    )
    ctx = make_ctx(*WIZARD, targets=targets)

    assert connect_repository(ctx) is None

    output = terminal.output  # type: ignore[attr-defined]
    assert "was not found" in output and "added to that project as a Developer" in output
    assert db.scalars(select(RepoConnection)).all() == []


def test_only_the_current_repositorys_workflows_are_listed_and_found(
    make_ctx: Callable[..., CliContext], db: Session
) -> None:
    from gtaf_factory.cli.queries import active_workflows, find_workflow

    targets = targets_for(MemorySecretStore(), Verifier())
    on_env = quick_workflow(make_ctx(targets=targets), "A problem on the default repository.")
    ctx = make_ctx(*WIZARD, "y" + ENTER, ENTER, targets=targets)
    assert connect_repository(ctx) is not None
    on_connection = quick_workflow(ctx, "A problem on the connected repository.")
    assert on_env is not None and on_connection is not None

    def listed() -> set[uuid.UUID]:
        return {row.workflow_id for row in active_workflows(db, target=ctx.repo_scope)}

    assert on_connection in listed() and on_env not in listed()
    assert find_workflow(db, str(on_env), ctx.repo_scope) is None
    assert find_workflow(db, str(on_connection)[:8], ctx.repo_scope) is not None
    targets.use_default()
    assert on_env in listed() and on_connection not in listed()
    assert find_workflow(db, str(on_connection), ctx.repo_scope) is None
    everything = {row.workflow_id for row in active_workflows(db)}
    assert {on_env, on_connection} <= everything


def test_env_workflows_of_another_repository_are_not_listed(
    make_ctx: Callable[..., CliContext], db: Session
) -> None:
    """``.env`` was pointed at several repositories in turn; their workflows all have no
    connection id, so they are told apart by the project path of the profile they pinned."""
    from gtaf_factory.cli.queries import active_workflows, find_workflow, waiting_counts
    from gtaf_factory.database.models.repo_profile import RepoProfile
    from gtaf_factory.database.models.workflow import Workflow, WorkflowState

    ctx = make_ctx(targets=targets_for(MemorySecretStore(), Verifier()))
    here = ctx.repo_scope
    assert here is not None and here.connection_id is None

    def workflow(path: str | None) -> uuid.UUID:
        profile_id = None
        if path is not None:
            profile = RepoProfile(
                project_path=path,
                branch="main",
                commit_sha="0" * 40,
                schema_version="1",
                prompt_version="1",
                content={},
                content_hash="0" * 64,
            )
            db.add(profile)
            db.flush()
            profile_id = profile.profile_id
        row = Workflow(name=f"wf {path}", created_by="tests@example.invalid")
        row.repo_profile_id = profile_id
        db.add(row)
        db.flush()
        row.current_state = WorkflowState.AWAITING_PRODUCT_APPROVAL
        db.commit()
        return row.workflow_id

    mine = workflow(here.project_path.upper())  # the path is compared without case
    other = workflow("someone/other-repo")
    unplaced = workflow(None)  # stopped before the PM step: kept visible so it can be deleted

    listed = {row.workflow_id for row in active_workflows(db, target=here)}
    assert mine in listed and unplaced in listed and other not in listed
    assert find_workflow(db, str(other), here) is None
    assert find_workflow(db, str(other)[:8], here) is None
    assert find_workflow(db, str(mine), here) is not None
    assert waiting_counts(db, here)[WorkflowState.AWAITING_PRODUCT_APPROVAL] == 2
