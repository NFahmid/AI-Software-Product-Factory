"""RepoConnectionService: verified connections, secrets only in the store, one project per token."""

from __future__ import annotations

import json
import uuid
from collections.abc import Generator
from datetime import UTC, datetime

import pytest
from pydantic import SecretStr
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from gtaf_factory.database.config import Settings
from gtaf_factory.database.models.repo_connection import LlmKeySource, RepoConnection
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.database.session import engine as db_engine
from gtaf_factory.factory_common.redaction import default_redactor
from gtaf_factory.factory_common.secret_store import MemorySecretStore, SecretKind
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.models import RepositoryVerification
from gtaf_factory.orchestrator.engineer.run_models import EngineeringSettings
from gtaf_factory.orchestrator.repo_connections.models import RepoCredentials, RepoTarget
from gtaf_factory.orchestrator.repo_connections.service import (
    ConnectionArchivedError,
    CredentialMismatchError,
    MissingCredentialsError,
    NewConnection,
    RepoConnectionError,
    RepoConnectionService,
)
from gtaf_factory.orchestrator.repo_connections.settings import (
    app_settings_for,
    engineering_settings_for,
    gitlab_settings_for,
)

READ, WRITE, MR = (
    "glpat-" + "read-0123456789",
    "glpat-" + "write-0123456789",
    "glpat-" + "mr-0123456789",
)
LLM = "sk-or-v1-connection-key-0123456789"


@pytest.fixture()
def db() -> Generator[Session, None, None]:
    connection = db_engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        session.close()
        if transaction.is_active:
            transaction.rollback()
        connection.close()
        default_redactor.clear()


def verification(project_id: int = 42, path: str = "team/app") -> RepositoryVerification:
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


class FakeVerifier:
    def __init__(self, result: RepositoryVerification) -> None:
        self.result = result
        self.seen: list[GitLabSettings] = []

    def __call__(self, settings: GitLabSettings) -> RepositoryVerification:
        self.seen.append(settings)
        return self.result


def credentials(*, llm: str | None = None) -> RepoCredentials:
    return RepoCredentials(
        gitlab_read=SecretStr(READ),
        gitlab_write=SecretStr(WRITE),
        gitlab_mr=SecretStr(MR),
        llm_api_key=SecretStr(llm) if llm else None,
    )


def new(label: str = "app", project: str = "team/app") -> NewConnection:
    return NewConnection(
        label=label,
        gitlab_url="https://gitlab.example.com",
        project_path=project,
        base_branch="main",
        bot_name="factory-bot",
        bot_email="bot@example.invalid",
    )


def base_gitlab() -> GitLabSettings:
    return GitLabSettings(  # type: ignore[call-arg]
        _env_file=None,
        gitlab_target_project="default/repo",
        gitlab_base_branch="main",
        gitlab_read_token="glpat-" + "env-read-0000000",
        gitlab_write_token="glpat-" + "env-write-000000",
        gitlab_mr_token="glpat-" + "env-mr-000000000",
    )


def make_service(
    db: Session, result: RepositoryVerification | None = None
) -> RepoConnectionService:
    return RepoConnectionService(
        db, MemorySecretStore(), verifier=FakeVerifier(result or verification())
    )


def created(service: RepoConnectionService, **kwargs: object) -> RepoConnection:
    args: dict[str, object] = {
        "created_by": "dev@example.com",
        "allowed": True,
        "save_secrets": True,
    }
    args.update(kwargs)
    return service.create(new(), credentials(), verification(), **args)  # type: ignore[arg-type]


def test_secrets_go_to_the_store_and_never_to_the_database(db: Session) -> None:
    service = make_service(db)
    row = service.create(
        new(),
        credentials(llm=LLM),
        verification(),
        created_by="dev@example.com",
        allowed=True,
        save_secrets=True,
    )

    dumped = db.execute(
        text("select row_to_json(c)::text from repo_connections c where connection_id = :id"),
        {"id": row.connection_id},
    ).scalar_one()
    for secret in (READ, WRITE, MR, LLM):
        assert secret not in dumped
    loaded = service.load_credentials(row.connection_id)
    assert loaded.gitlab_write.get_secret_value() == WRITE
    assert loaded.llm_api_key is not None and loaded.llm_api_key.get_secret_value() == LLM
    assert row.llm_key_source is LlmKeySource.CONNECTION
    assert json.loads(json.dumps(row.verification))["write_access_level"] == 30


def test_no_column_of_the_connection_table_is_meant_for_a_secret(db: Session) -> None:
    columns = {c["name"] for c in inspect(db.get_bind()).get_columns("repo_connections")}
    assert not {
        c for c in columns if any(w in c for w in ("token", "secret", "password", "key"))
    } - {"llm_key_source"}


def test_project_spelling_comes_from_gitlab_not_from_what_was_typed(db: Session) -> None:
    service = make_service(db)
    row = service.create(
        new(project="TEAM/App"),
        credentials(),
        verification(path="team/app"),
        created_by="dev@example.com",
        allowed=False,
        save_secrets=True,
    )
    assert row.project_path == "team/app" and row.gitlab_project_id == 42
    assert row.allowed is False and row.approved_by is None


def test_a_second_connection_for_the_same_project_is_refused(db: Session) -> None:
    service = make_service(db)
    created(service)
    with pytest.raises(RepoConnectionError):
        service.create(
            new(label="other"),
            credentials(),
            verification(),
            created_by="dev@example.com",
            allowed=True,
            save_secrets=True,
        )


def test_credentials_for_another_project_are_refused(db: Session) -> None:
    service = make_service(db, verification(project_id=99, path="evil/other"))
    row = created(make_service(db))
    target = RepoTarget(
        label=row.label,
        gitlab_url=row.gitlab_url,
        project_path=row.project_path,
        base_branch="main",
        bot_name="b",
        bot_email="b@example.invalid",
        connection_id=row.connection_id,
        gitlab_project_id=row.gitlab_project_id,
    )
    with pytest.raises(CredentialMismatchError):
        service.verify(target, credentials(), base_gitlab())
    with pytest.raises(CredentialMismatchError):
        service.update_credentials(
            row.connection_id, credentials(), verification(project_id=99), save_secrets=True
        )


def test_verification_uses_the_candidate_tokens_not_the_env_ones(db: Session) -> None:
    fake = FakeVerifier(verification())
    service = RepoConnectionService(db, MemorySecretStore(), verifier=fake)
    target = RepoTarget(
        label="app",
        gitlab_url="https://gitlab.example.com",
        project_path="team/app",
        base_branch="main",
        bot_name="b",
        bot_email="b@example.invalid",
    )
    service.verify(target, credentials(), base_gitlab())

    seen = fake.seen[0]
    assert seen.gitlab_target_project == "team/app"
    assert seen.gitlab_write_token.get_secret_value() == WRITE
    assert seen.gitlab_url == "https://gitlab.example.com"
    assert WRITE not in repr(seen) and WRITE not in str(seen.model_dump())
    assert default_redactor.redact(f"x {MR} y") == "x [REDACTED] y"


def test_missing_secrets_are_reported_without_falling_back(db: Session) -> None:
    service = make_service(db)
    row = created(service)
    service.forget_secrets(row.connection_id)

    with pytest.raises(MissingCredentialsError) as raised:
        service.load_credentials(row.connection_id)
    assert "gitlab_read" in str(raised.value)


def test_not_saving_with_a_persistent_store_writes_nothing(db: Session) -> None:
    class PersistentMemory(MemorySecretStore):
        persistent = True  # type: ignore[assignment]

    store = PersistentMemory()
    service = RepoConnectionService(db, store, verifier=FakeVerifier(verification()))
    row = created(service, save_secrets=False)

    assert store.get(row.connection_id, SecretKind.GITLAB_READ) is None


def test_archive_removes_secrets_and_blocks_use_and_can_be_revived(db: Session) -> None:
    service = make_service(db)
    row = created(service)
    workflow = Workflow(name="w", created_by="dev", repo_connection_id=row.connection_id)
    db.add(workflow)
    db.flush()
    assert service.workflows_using(row.connection_id) == 1

    service.archive(row.connection_id)

    assert service.store.get(row.connection_id, SecretKind.GITLAB_READ) is None
    with pytest.raises(ConnectionArchivedError):
        service.load_credentials(row.connection_id)
    assert service.find("team/app") is None
    revived = created(service)
    assert revived.connection_id == row.connection_id and revived.archived_at is None


def test_settings_are_derived_without_touching_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITLAB_TARGET_PROJECT", "env/wins-if-buggy")
    target = RepoTarget(
        label="app",
        gitlab_url="https://gitlab.example.com",
        project_path="team/app",
        base_branch="develop",
        bot_name="factory-bot",
        bot_email="bot@example.invalid",
        connection_id=uuid.uuid4(),
        allowed=True,
    )
    gl = gitlab_settings_for(target, credentials(), base_gitlab())
    app = app_settings_for(credentials(llm=LLM), Settings(_env_file=None))  # type: ignore[call-arg]
    eng = engineering_settings_for(
        target,
        EngineeringSettings(_env_file=None, engineering_allowed_projects="default/repo"),  # type: ignore[call-arg]
    )

    assert gl.gitlab_target_project == "team/app" and gl.gitlab_base_branch == "develop"
    assert gl.gitlab_mr_token.get_secret_value() == MR
    assert app.openrouter_api_key.get_secret_value() == LLM
    assert eng.allowed_projects == frozenset({"default/repo", "team/app"})


def test_an_unapproved_connection_is_not_added_to_the_allow_list() -> None:
    target = RepoTarget(
        label="app",
        gitlab_url="https://gitlab.example.com",
        project_path="team/app",
        base_branch="main",
        bot_name="b",
        bot_email="b@example.invalid",
        connection_id=uuid.uuid4(),
        allowed=False,
    )
    base = EngineeringSettings(_env_file=None, engineering_allowed_projects="default/repo")  # type: ignore[call-arg]
    assert engineering_settings_for(target, base).allowed_projects == frozenset({"default/repo"})


def test_the_env_default_is_passed_through_unchanged() -> None:
    base = base_gitlab()
    target = RepoTarget(
        label="default",
        gitlab_url=base.gitlab_url,
        project_path="default/repo",
        base_branch="main",
        bot_name=base.gitlab_bot_name,
        bot_email=base.gitlab_bot_email,
    )
    assert gitlab_settings_for(target, None, base) is base


def _settings_file_repo(monkeypatch: pytest.MonkeyPatch, project: str) -> None:
    monkeypatch.setenv("GITLAB_URL", "https://gitlab.example.com")
    monkeypatch.setenv("GITLAB_TARGET_PROJECT", project)
    monkeypatch.setenv("GITLAB_READ_TOKEN", "glpat-" + "env-read-0000000")
    monkeypatch.setenv("GITLAB_WRITE_TOKEN", "glpat-" + "env-write-000000")
    monkeypatch.setenv("GITLAB_MR_TOKEN", "glpat-" + "env-mr-000000000")


def test_the_settings_file_repository_uses_its_tokens_when_none_are_saved(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server without a keyring: a connection to the settings file's own repository still
    works in another process (the automation service)."""
    _settings_file_repo(monkeypatch, "Team/App")
    service = make_service(db)
    row = created(service)
    service.forget_secrets(row.connection_id)

    loaded = service.load_credentials(row.connection_id)

    assert loaded.gitlab_read.get_secret_value() == "glpat-" + "env-read-0000000"
    assert loaded.gitlab_mr.get_secret_value() == "glpat-" + "env-mr-000000000"


def test_saved_tokens_win_over_the_settings_file(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _settings_file_repo(monkeypatch, "team/app")
    service = make_service(db)
    row = created(service)

    assert service.load_credentials(row.connection_id).gitlab_read.get_secret_value() == READ


def test_the_settings_file_tokens_never_serve_another_repository(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _settings_file_repo(monkeypatch, "team/other")
    service = make_service(db)
    row = created(service)
    service.forget_secrets(row.connection_id)

    with pytest.raises(MissingCredentialsError):
        service.load_credentials(row.connection_id)
