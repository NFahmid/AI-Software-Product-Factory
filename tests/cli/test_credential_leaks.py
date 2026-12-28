"""No credential typed into the CLI ends up anywhere but the secret store.

Connect a repository (tokens and an LLM key typed hidden), create a workflow on it, resolve its
settings, then look everywhere a value could leak: every row of every table, the captured logs,
the terminal, the prompt history and the CLI's config directory.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.screens.new_workflow import quick_workflow
from gtaf_factory.cli.screens.repos import connect_repository
from gtaf_factory.factory_common.redaction import default_redactor
from gtaf_factory.factory_common.secret_store import KeyringSecretStore
from tests.cli.support import ENTER
from tests.cli.test_repos import Verifier, history_strings, targets_for
from tests.repo_connections.test_secret_store import DictKeyring

READ = "glpat-" + "leakcheck-read-0123456789"
WRITE = "glpat-" + "leakcheck-write-0123456789"
MR = "glpat-" + "leakcheck-mr-0123456789"
LLM = "sk-or-v1-leakcheck-0123456789abcdef"
SECRETS = (READ, WRITE, MR, LLM)


@pytest.fixture(autouse=True)
def _clean_redactor() -> object:
    yield
    default_redactor.clear()


def test_typed_credentials_live_only_in_the_secret_store(
    make_ctx: Callable[..., CliContext],
    db: Session,
    terminal: object,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    backend = DictKeyring()
    targets = targets_for(KeyringSecretStore(backend), Verifier())
    keys = [
        "https://gitlab.example.com/team/app" + ENTER,  # repository link
        ENTER,  # base branch
        ENTER,  # name
        ENTER,  # author name
        ENTER,  # author email
        READ + ENTER,
        "n" + ENTER,  # separate write and MR tokens
        WRITE + ENTER,
        MR + ENTER,
        "n" + ENTER,  # not the .env LLM key
        LLM + ENTER,
        "y" + ENTER,  # allow push
        "y" + ENTER,  # save in the OS store
    ]
    ctx = make_ctx(*keys, targets=targets)

    chosen = connect_repository(ctx)
    assert chosen is not None
    workflow_id = quick_workflow(ctx, "Readers want to delete a planned session by its id.")
    assert workflow_id is not None
    with ctx.session() as session:
        resolved = targets.for_workflow(session, workflow_id)
        repr(resolved)  # a repr of the settings must not reveal anything either
    assert resolved.app.openrouter_api_key.get_secret_value() == LLM

    assert set(backend.values.values()) == set(SECRETS)  # every secret is in the store ...

    places: dict[str, str] = {}
    for table in inspect(db.get_bind()).get_table_names():
        rows = db.execute(text(f'select row_to_json(t)::text from "{table}" t')).scalars().all()
        places[f"table {table}"] = "\n".join(rows)
    places["logs"] = caplog.text
    places["terminal"] = terminal.output  # type: ignore[attr-defined]
    places["history"] = "\n".join(history_strings(ctx))
    places["resolved repr"] = repr(resolved) + str(resolved.gitlab) + str(resolved.app)
    places["config dir"] = "\n".join(
        p.read_text(encoding="utf-8", errors="replace") for p in tmp_path.rglob("*") if p.is_file()
    )
    for where, content in places.items():  # ... and nowhere else
        for secret in SECRETS:
            assert secret not in content, f"{secret[:14]}... leaked into {where}"
