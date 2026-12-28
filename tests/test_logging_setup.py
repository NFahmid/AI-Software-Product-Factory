"""One structured log format: keys, context (workflow, stage, request id), levels, no secrets."""

from __future__ import annotations

import io
import json
import logging
import uuid
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from gtaf_factory.factory_common.logging_setup import (
    HANDLER_NAME,
    configure_logging,
    current_context,
    in_stage,
    log_context,
    set_correlation_id,
)
from tests.failure_paths.conftest import client as api_client  # noqa: F401
from tests.failure_paths.conftest import db, fake_llm, sleeps  # noqa: F401

KEYS = {"ts", "level", "logger", "message", "workflow_id", "stage", "correlation_id", "exception"}
TOKEN = "glpat-" + "AbCdEfGhIjKlMnOpQrSt"


@pytest.fixture()
def logs() -> Generator[io.StringIO, None, None]:
    """The structured handler writing into a buffer, removed again afterwards."""
    stream = io.StringIO()
    root = logging.getLogger()
    saved_level = root.level
    for existing in [h for h in root.handlers if h.get_name() == HANDLER_NAME]:
        root.removeHandler(existing)
    configure_logging("DEBUG", stream=stream)
    try:
        yield stream
    finally:
        for existing in [h for h in root.handlers if h.get_name() == HANDLER_NAME]:
            root.removeHandler(existing)
        root.setLevel(saved_level)


def lines(stream: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def test_every_record_is_one_json_object_with_the_same_keys(logs: io.StringIO) -> None:
    logging.getLogger("a.b").info("hello %s", "world")
    logging.getLogger("c").warning("careful")

    records = lines(logs)

    assert [set(r) for r in records] == [KEYS, KEYS]
    assert records[0]["message"] == "hello world" and records[0]["level"] == "INFO"
    assert records[0]["workflow_id"] is None and records[0]["stage"] is None  # unknown: null


def test_the_context_is_carried_without_passing_it_and_is_restored(logs: io.StringIO) -> None:
    wid = uuid.uuid4()
    baseline = current_context()  # another test in this process may have set a correlation id
    with log_context(workflow_id=wid, correlation_id="req-1"):
        with log_context(stage="ci"):
            logging.getLogger("x").info("inside")
        logging.getLogger("x").info("outer")
    logging.getLogger("x").info("after")

    inside, outer, after = lines(logs)

    assert (inside["workflow_id"], inside["stage"], inside["correlation_id"]) == (
        str(wid),
        "ci",
        "req-1",
    )
    assert (outer["workflow_id"], outer["stage"]) == (str(wid), None)
    assert (after["workflow_id"], after["stage"], after["correlation_id"]) == (
        baseline["workflow_id"],
        baseline["stage"],
        baseline["correlation_id"],
    )


def test_a_stage_decorator_finds_the_workflow_id_whatever_the_signature(
    logs: io.StringIO,
) -> None:
    wid = uuid.uuid4()

    class Service:
        @in_stage("review")
        def run(self, workflow_id: uuid.UUID) -> None:
            logging.getLogger("svc").info("running")

        @in_stage("engineering")
        def other(self, first: int, *, workflow_id: uuid.UUID) -> None:
            logging.getLogger("svc").info("keyword")

    @in_stage("engineering")
    def function(workflow_id: uuid.UUID, iteration: int) -> None:
        logging.getLogger("fn").info("function")

    Service().run(wid)
    Service().other(1, workflow_id=wid)
    function(wid, 2)

    for record, stage in zip(lines(logs), ("review", "engineering", "engineering"), strict=True):
        assert (record["workflow_id"], record["stage"]) == (str(wid), stage)
    assert current_context()["workflow_id"] is None  # nothing leaked out of the calls


def test_threads_do_not_share_a_context(logs: io.StringIO) -> None:
    def work(name: str) -> None:
        with log_context(workflow_id=name, stage="s"):
            logging.getLogger("t").info("from %s", name)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(work, ["wf-one", "wf-two"]))

    by_message = {r["message"]: r["workflow_id"] for r in lines(logs)}
    assert by_message == {"from wf-one": "wf-one", "from wf-two": "wf-two"}


def test_secrets_are_redacted_whichever_logger_wrote_them_exception_text_included(
    logs: io.StringIO,
) -> None:
    plain = logging.getLogger("not.a.factory.logger")  # no RedactingFilter of its own
    try:
        raise RuntimeError(f"cannot reach https://oauth2:{TOKEN}@host/x")
    except RuntimeError:
        plain.exception("failed with %s", TOKEN)

    (record,) = lines(logs)

    assert TOKEN not in json.dumps(record)
    assert record["exception"] and "RuntimeError" in record["exception"]
    assert record["level"] == "ERROR"


def test_configuring_twice_keeps_one_handler_and_a_bad_level_is_refused(logs: io.StringIO) -> None:
    again = configure_logging("WARNING", stream=io.StringIO())

    handlers = [h for h in logging.getLogger().handlers if h.get_name() == HANDLER_NAME]
    assert handlers == [again] and len(handlers) == 1
    with pytest.raises(ValueError):
        configure_logging("LOUD")


def test_a_command_line_run_gets_one_correlation_id_for_the_whole_process(
    logs: io.StringIO,
) -> None:
    given = set_correlation_id("run-42")
    logging.getLogger("cli").info("started")
    set_correlation_id("")  # restore: a new id is generated for the empty value
    assert given == "run-42" and lines(logs)[0]["correlation_id"] == "run-42"


# ----- the API --------------------------------------------------------------------------------


def test_each_request_gets_a_correlation_id_the_workflow_and_an_access_line(
    api_client: TestClient,
    logs: io.StringIO,
) -> None:
    workflow_id = api_client.post("/workflows", json={"title": "t", "description": "d"}).json()[
        "workflow_id"
    ]
    logs.truncate(0)
    logs.seek(0)

    response = api_client.get(f"/workflows/{workflow_id}", headers={"X-Request-ID": "trace-abc.1"})

    assert response.headers["X-Request-ID"] == "trace-abc.1"
    access = [r for r in lines(logs) if r["logger"] == "gtaf_factory.api.main"]
    assert len(access) == 1
    assert access[0]["workflow_id"] == workflow_id and access[0]["correlation_id"] == "trace-abc.1"
    assert "GET" in access[0]["message"] and "200" in access[0]["message"]


def test_an_unsafe_request_id_is_replaced_not_logged(
    api_client: TestClient,
    logs: io.StringIO,
) -> None:
    response = api_client.get("/health", headers={"X-Request-ID": "bad id\twith spaces"})

    assert response.headers["X-Request-ID"] != "bad id\twith spaces"
    assert len(response.headers["X-Request-ID"]) == 16
    assert "bad id" not in logs.getvalue()
