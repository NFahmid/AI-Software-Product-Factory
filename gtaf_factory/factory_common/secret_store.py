"""Where the credentials of a repository connection are kept: the operating system's store.

A ``RepoConnection`` row (``gtaf_factory.database.models.repo_connection``) holds only non-secret metadata. Its
GitLab tokens and optional language-model keys are kept here, keyed by the connection id:

* ``KeyringSecretStore``: the operating system's credential store through ``keyring`` (Windows
  Credential Manager, macOS Keychain, the Secret Service on Linux). Encrypted at rest by the OS and
  tied to the signed-in user.
* ``MemorySecretStore``: this process only. Used when no usable OS store exists (a headless Linux
  box without a Secret Service), or when ``FACTORY_SECRET_STORE=memory``. Nothing is persisted: the
  person enters the tokens again in a later session.

There is deliberately no third option. Secrets are **never** written to a plaintext file, the
database, the audit trail or the CLI's config directory.

Every value read from or written to a store is registered with the process-wide redactor
(``gtaf_factory.factory_common.redaction.default_redactor``) at once, so it is masked in every log line, error
message, audit record and text sent to a model from then on. Errors raised here never contain a
secret value: they name the connection and the kind, nothing else.
"""

from __future__ import annotations

import enum
import os
import threading
import uuid
from typing import Protocol

from pydantic import SecretStr

from gtaf_factory.factory_common.redaction import default_redactor

SERVICE_NAME = "gtaf-product-factory"
#: ``memory`` forces the in-process store (tests, or a person who wants nothing persisted).
ENV_SECRET_STORE = "FACTORY_SECRET_STORE"


class SecretKind(enum.StrEnum):
    GITLAB_READ = "gitlab_read"
    GITLAB_WRITE = "gitlab_write"
    GITLAB_MR = "gitlab_mr"
    LLM_API_KEY = "llm_api_key"
    REVIEWER_LLM_API_KEY = "reviewer_llm_api_key"


class SecretStoreError(Exception):
    """The store could not be read or written. The message never contains a secret."""


class SecretStore(Protocol):
    @property
    def persistent(self) -> bool:
        """True when a stored secret survives this process."""
        ...

    @property
    def description(self) -> str:
        """Where secrets go, in words for the person at the terminal."""
        ...

    def get(self, connection_id: uuid.UUID, kind: SecretKind) -> SecretStr | None: ...
    def set(self, connection_id: uuid.UUID, kind: SecretKind, value: SecretStr) -> None: ...
    def delete(self, connection_id: uuid.UUID, kind: SecretKind) -> None: ...


def _username(connection_id: uuid.UUID, kind: SecretKind) -> str:
    return f"{connection_id}/{kind.value}"


def _checked(value: SecretStr) -> str:
    raw = value.get_secret_value()
    if not raw or raw != raw.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise SecretStoreError("a secret must be non-empty, with no spaces around it")
    return raw


def delete_all(store: SecretStore, connection_id: uuid.UUID) -> None:
    """Remove every secret of ``connection_id`` (deleting a missing one is not an error)."""
    for kind in SecretKind:
        store.delete(connection_id, kind)


class MemorySecretStore:
    """Secrets for this process only; nothing is persisted."""

    persistent = False
    description = "this session only (not saved)"

    def __init__(self) -> None:
        self._values: dict[str, str] = {}
        self._lock = threading.Lock()

    def get(self, connection_id: uuid.UUID, kind: SecretKind) -> SecretStr | None:
        with self._lock:
            value = self._values.get(_username(connection_id, kind))
        if value is None:
            return None
        default_redactor.register(value)
        return SecretStr(value)

    def set(self, connection_id: uuid.UUID, kind: SecretKind, value: SecretStr) -> None:
        raw = _checked(value)
        default_redactor.register(raw)
        with self._lock:
            self._values[_username(connection_id, kind)] = raw

    def delete(self, connection_id: uuid.UUID, kind: SecretKind) -> None:
        with self._lock:
            self._values.pop(_username(connection_id, kind), None)


class KeyringSecretStore:
    """Secrets in the operating system's credential store, through ``keyring``."""

    persistent = True

    def __init__(self, backend: object | None = None) -> None:
        import keyring

        self._keyring = backend if backend is not None else keyring.get_keyring()

    @property
    def description(self) -> str:
        return f"the operating system's credential store ({type(self._keyring).__name__})"

    def get(self, connection_id: uuid.UUID, kind: SecretKind) -> SecretStr | None:
        try:
            value = self._keyring.get_password(SERVICE_NAME, _username(connection_id, kind))  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 - backend errors vary by platform
            raise SecretStoreError(
                f"cannot read the {kind.value} credential of connection {connection_id} "
                f"({type(exc).__name__})"
            ) from None
        if not value:
            return None
        default_redactor.register(value)
        return SecretStr(value)

    def set(self, connection_id: uuid.UUID, kind: SecretKind, value: SecretStr) -> None:
        raw = _checked(value)
        default_redactor.register(raw)
        try:
            self._keyring.set_password(SERVICE_NAME, _username(connection_id, kind), raw)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            raise SecretStoreError(
                f"cannot save the {kind.value} credential of connection {connection_id} "
                f"({type(exc).__name__})"
            ) from None

    def delete(self, connection_id: uuid.UUID, kind: SecretKind) -> None:
        import keyring.errors

        try:
            self._keyring.delete_password(SERVICE_NAME, _username(connection_id, kind))  # type: ignore[attr-defined]
        except keyring.errors.PasswordDeleteError:
            return  # nothing stored: already gone
        except Exception as exc:  # noqa: BLE001
            raise SecretStoreError(
                f"cannot delete the {kind.value} credential of connection {connection_id} "
                f"({type(exc).__name__})"
            ) from None


def _usable_keyring() -> object | None:
    """The OS keyring backend, or None when there is none worth trusting."""
    try:
        import keyring
        from keyring.backends import chainer, fail, null
    except ImportError:
        return None
    backend = keyring.get_keyring()
    if isinstance(backend, (fail.Keyring, null.Keyring)):
        return None
    if isinstance(backend, chainer.ChainerBackend) and not backend.backends:
        return None
    # keyrings.alt holds plaintext / weakly encrypted file stores: not acceptable for tokens.
    if type(backend).__module__.startswith("keyrings.alt"):
        return None
    try:
        priority = float(getattr(backend, "priority", 0))
    except Exception:  # noqa: BLE001 - some backends compute priority lazily and may raise
        return None
    return backend if priority > 0 else None


def default_secret_store(environ: dict[str, str] | None = None) -> SecretStore:
    """The OS credential store when one is usable, else an in-memory store for this session."""
    env = os.environ if environ is None else environ
    if env.get(ENV_SECRET_STORE, "").strip().lower() == "memory":
        return MemorySecretStore()
    backend = _usable_keyring()
    if backend is None:
        return MemorySecretStore()
    return KeyringSecretStore(backend)


__all__ = [
    "ENV_SECRET_STORE",
    "SERVICE_NAME",
    "KeyringSecretStore",
    "MemorySecretStore",
    "SecretKind",
    "SecretStore",
    "SecretStoreError",
    "default_secret_store",
    "delete_all",
]
