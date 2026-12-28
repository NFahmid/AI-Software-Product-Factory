"""With the database down, `factory` says so in a few lines instead of a traceback."""

from __future__ import annotations

import pytest

from gtaf_factory.cli import bootstrap as cli_bootstrap
from gtaf_factory.cli.app import EXIT_ERROR, _start
from gtaf_factory.cli.settings import CliOptions


def test_an_unreachable_database_gets_a_clear_message_and_no_traceback(
    make_ctx, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx = make_ctx(db_check=lambda: False)
    monkeypatch.setattr(cli_bootstrap, "build_context", lambda options: ctx)

    code = _start(CliOptions(), None)

    err = capsys.readouterr().err
    assert code == EXIT_ERROR
    assert "cannot reach the database at" in err
    assert "docker compose up -d postgres" in err
    assert "Traceback" not in err


def test_a_reachable_database_does_not_stop_the_start(
    make_ctx, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx = make_ctx(db_check=lambda: True)
    monkeypatch.setattr(cli_bootstrap, "build_context", lambda options: ctx)
    monkeypatch.setattr(
        "gtaf_factory.cli.screens.repos.choose_target",
        lambda c, r: (_ for _ in ()).throw(EOFError()),
    )

    assert _start(CliOptions(), None) == 0  # the scripted keyboard ended: a clean exit
    assert "cannot reach the database" not in capsys.readouterr().err
