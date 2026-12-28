"""The secret store: OS keyring round-trip, in-memory fallback, redaction, no plaintext anywhere."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import keyring
import keyring.errors
import pytest
from keyring.backend import KeyringBackend
from keyring.backends import fail
from pydantic import SecretStr

from gtaf_factory.factory_common.redaction import REDACTED, default_redactor
from gtaf_factory.factory_common.secret_store import (
    SERVICE_NAME,
    KeyringSecretStore,
    MemorySecretStore,
    SecretKind,
    SecretStoreError,
    default_secret_store,
    delete_all,
)

TOKEN = "glpat-" + "store-test-0123456789"


class DictKeyring(KeyringBackend):
    """An in-memory stand-in for the OS keyring (records exactly what it was given)."""

    priority = 1  # type: ignore[assignment]

    def __init__(self) -> None:
        super().__init__()
        self.values: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.values.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.values[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if (service, username) not in self.values:
            raise keyring.errors.PasswordDeleteError("missing")
        del self.values[(service, username)]


class BrokenKeyring(DictKeyring):
    def get_password(self, service: str, username: str) -> str | None:
        raise RuntimeError(f"backend exploded while reading {username}")

    def set_password(self, service: str, username: str, password: str) -> None:
        raise RuntimeError(f"backend refused {password}")


@pytest.fixture(autouse=True)
def _clean_redactor() -> Any:
    yield
    default_redactor.clear()


def test_keyring_round_trip_keys_by_connection_and_kind() -> None:
    backend = DictKeyring()
    store = KeyringSecretStore(backend)
    cid = uuid.uuid4()

    store.set(cid, SecretKind.GITLAB_READ, SecretStr(TOKEN))

    assert backend.values == {(SERVICE_NAME, f"{cid}/gitlab_read"): TOKEN}
    got = store.get(cid, SecretKind.GITLAB_READ)
    assert got is not None and got.get_secret_value() == TOKEN
    assert store.get(cid, SecretKind.GITLAB_WRITE) is None
    assert store.get(uuid.uuid4(), SecretKind.GITLAB_READ) is None
    assert store.persistent


def test_delete_all_removes_every_kind_and_tolerates_missing_ones() -> None:
    backend = DictKeyring()
    store = KeyringSecretStore(backend)
    cid = uuid.uuid4()
    store.set(cid, SecretKind.GITLAB_READ, SecretStr(TOKEN))
    store.set(cid, SecretKind.LLM_API_KEY, SecretStr("sk-or-v1-abcdef123456"))

    delete_all(store, cid)

    assert backend.values == {}


def test_stored_and_loaded_values_are_masked_everywhere() -> None:
    store = KeyringSecretStore(DictKeyring())
    store.set(uuid.uuid4(), SecretKind.GITLAB_MR, SecretStr("plain-secret-value-xyz"))

    assert default_redactor.redact("token plain-secret-value-xyz here") == f"token {REDACTED} here"


def test_backend_errors_never_carry_the_secret() -> None:
    store = KeyringSecretStore(BrokenKeyring())
    cid = uuid.uuid4()

    with pytest.raises(SecretStoreError) as saving:
        store.set(cid, SecretKind.GITLAB_WRITE, SecretStr("never-in-an-error-123"))
    with pytest.raises(SecretStoreError) as reading:
        store.get(cid, SecretKind.GITLAB_WRITE)

    for raised in (saving.value, reading.value):
        assert "never-in-an-error-123" not in str(raised)
        assert raised.__cause__ is None and raised.__suppress_context__


@pytest.mark.parametrize("bad", ["", " padded ", "with\nnewline"])
def test_blank_or_padded_values_are_refused(bad: str) -> None:
    with pytest.raises(SecretStoreError):
        MemorySecretStore().set(uuid.uuid4(), SecretKind.GITLAB_READ, SecretStr(bad))


def test_memory_store_is_not_persistent_and_keeps_values_apart() -> None:
    store = MemorySecretStore()
    a, b = uuid.uuid4(), uuid.uuid4()
    store.set(a, SecretKind.GITLAB_READ, SecretStr("token-for-a-1234"))

    assert not store.persistent
    assert store.get(b, SecretKind.GITLAB_READ) is None
    got = store.get(a, SecretKind.GITLAB_READ)
    assert got is not None and got.get_secret_value() == "token-for-a-1234"


def test_default_store_falls_back_to_memory_without_a_usable_keyring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(keyring, "get_keyring", lambda: fail.Keyring())

    assert isinstance(default_secret_store({}), MemorySecretStore)


def test_default_store_can_be_forced_to_memory() -> None:
    assert isinstance(default_secret_store({"FACTORY_SECRET_STORE": "memory"}), MemorySecretStore)


def test_plaintext_file_backends_are_never_used(monkeypatch: pytest.MonkeyPatch) -> None:
    class PlaintextKeyring(DictKeyring):
        pass

    PlaintextKeyring.__module__ = "keyrings.alt.file"
    monkeypatch.setattr(keyring, "get_keyring", lambda: PlaintextKeyring())

    assert isinstance(default_secret_store({}), MemorySecretStore)


def test_no_file_is_written_by_either_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    for store in (KeyringSecretStore(DictKeyring()), MemorySecretStore()):
        store.set(uuid.uuid4(), SecretKind.GITLAB_READ, SecretStr(TOKEN))

    assert list(tmp_path.rglob("*")) == []
