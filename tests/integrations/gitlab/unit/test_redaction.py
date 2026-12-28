from __future__ import annotations

import json
import logging

import pytest
from pydantic import SecretStr

from gtaf_factory.integrations.gitlab.audit import AuditEvent, LoggingAuditSink
from gtaf_factory.integrations.gitlab.errors import GitLabIntegrationError, PolicyViolationError
from gtaf_factory.integrations.gitlab.git_runner import GitRunner
from gtaf_factory.integrations.gitlab.models import RepositoryMetadata
from gtaf_factory.integrations.gitlab.redaction import (
    REDACTED,
    Redactor,
    default_redactor,
    get_logger,
    redact,
)

TOKEN = "s3cr3t-Token-VALUE-0123456789"
PAT = "glpat-" + "AbCdEf0123456789_xyz"  # made up; split so secret scanners do not report it


@pytest.fixture(autouse=True)
def _registered():
    default_redactor.clear()
    default_redactor.register(SecretStr(TOKEN))
    yield
    default_redactor.clear()


def test_redacts_every_form():
    for text in [
        f"plain {TOKEN} inside",
        f"https://oauth2:{TOKEN}@gitlab.com/g/p.git",
        f"https://user:{TOKEN}@gitlab.com/g/p.git",
        f"oauth2:{TOKEN}@host",
        f"remote: {PAT} leaked",
        f"Authorization: Bearer {TOKEN}",
        f"authorization=Basic {TOKEN}",
        f"PRIVATE-TOKEN: {TOKEN}",
        f"{{'PRIVATE-TOKEN': '{TOKEN}'}}",
        f'{{"Authorization": "Bearer {TOKEN}"}}',
        f"GET /api?private_token={TOKEN}&x=1",
        f"https://gitlab.com/x?access_token={PAT}",
    ]:
        out = redact(text)
        assert TOKEN not in out and PAT not in out
        assert REDACTED in out


def test_pattern_redaction_without_registration():
    default_redactor.clear()
    assert PAT not in redact(f"token {PAT}")
    assert "hunter22" not in redact("https://oauth2:hunter22@gitlab.com/x.git")
    assert "hunter22" not in redact("PRIVATE-TOKEN: hunter22")


def test_plain_text_untouched():
    assert (
        redact("hello world, branch ai-factory/US-001-x")
        == "hello world, branch ai-factory/US-001-x"
    )


def test_short_or_empty_secrets_are_not_registered():
    r = Redactor()
    r.register("")
    r.register("ab")
    r.register(None)
    assert r.redact("ab cd") == "ab cd"


def test_redact_obj_recurses():
    obj = {"a": [TOKEN, {"b": (TOKEN,)}], TOKEN: 1, "n": 3, "s": SecretStr("zzzzzz"), "none": None}
    out = default_redactor.redact_obj(obj)
    assert TOKEN not in json.dumps(out)
    assert out["n"] == 3 and out["none"] is None


def test_exception_message_and_details_redacted():
    err = GitLabIntegrationError(
        f"failed with {TOKEN}", details={"url": f"https://x:{TOKEN}@h/", "l": [TOKEN]}
    )
    assert TOKEN not in str(err) and TOKEN not in repr(err.args)
    assert TOKEN not in json.dumps(err.to_dict())


def test_policy_error_redacts():
    err = PolicyViolationError(f"nope {PAT}", details={"k": PAT})
    assert PAT not in str(err) and PAT not in str(err.details)


def test_log_records_redacted(caplog):
    logger = get_logger("gtaf_factory.integrations.gitlab.test_child")
    with caplog.at_level(logging.DEBUG):
        logger.info("token=%s and %s", TOKEN, f"https://oauth2:{TOKEN}@h/x.git")
        logger.warning("extra", extra={"payload": {"t": TOKEN}})
        try:
            raise RuntimeError(f"boom {TOKEN}")
        except RuntimeError:
            logger.exception("while handling %s", PAT)
    text = caplog.text + " ".join(str(r.__dict__) for r in caplog.records)
    assert TOKEN not in text and PAT not in text


def test_audit_event_metadata_redacted_in_model_and_sink(caplog):
    event = AuditEvent(
        workflow_id="wf", event_type="x", metadata={"k": TOKEN, "nested": {"u": PAT}}
    )
    assert TOKEN not in json.dumps(event.metadata) and PAT not in json.dumps(event.metadata)
    with caplog.at_level(logging.INFO):
        LoggingAuditSink().emit(event)
    assert TOKEN not in caplog.text and PAT not in caplog.text
    assert '"event_type": "x"' in caplog.text


def test_git_stderr_redacted(tmp_path, monkeypatch):
    class _Done:
        returncode = 128
        stdout = f"out {TOKEN}"
        stderr = f"fatal: unable to access 'https://oauth2:{TOKEN}@h/x.git/': {PAT}"

    monkeypatch.setattr("subprocess.run", lambda *a, **k: _Done())
    runner = GitRunner()
    result = runner.run(["status"], cwd=tmp_path, scratch_dir=tmp_path / "s", check=False)
    assert TOKEN not in result.stdout + result.stderr and PAT not in result.stderr
    with pytest.raises(GitLabIntegrationError) as exc:
        runner.run(["status"], cwd=tmp_path, scratch_dir=tmp_path / "s")
    assert TOKEN not in str(exc.value) + json.dumps(exc.value.details)
    assert PAT not in str(exc.value) + json.dumps(exc.value.details)


def test_returned_models_have_no_secret_fields():
    for model in (RepositoryMetadata,):
        assert not any("token" in name for name in model.model_fields)
