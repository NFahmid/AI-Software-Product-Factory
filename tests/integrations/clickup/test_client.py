"""The ClickUp client can only touch the factory's own corner of ClickUp."""

from __future__ import annotations

import json

import httpx
import pytest
from pydantic import SecretStr

from gtaf_factory.integrations.clickup.client import ClickUpClient, ClickUpError, OutOfScope
from gtaf_factory.integrations.clickup.config import ClickUpSettings

ROOT = "9012345678901234"
TOKEN = "pk_secret_token_123"


def settings() -> ClickUpSettings:
    return ClickUpSettings(
        clickup_api_token=SecretStr(TOKEN), clickup_root_folder_id=ROOT, _env_file=None
    )


class Recorder:
    def __init__(self, answers: dict[tuple[str, str], tuple[int, dict]] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.answers = answers or {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = (request.method, request.url.path)
        status, body = self.answers.get(key, (200, {"id": "abc123", "url": "https://x/t/abc123"}))
        return httpx.Response(status, json=body)


def client(rec: Recorder) -> ClickUpClient:
    return ClickUpClient(settings(), transport=httpx.MockTransport(rec), sleep=lambda _s: None)


def test_it_is_off_without_both_values() -> None:
    off = ClickUpSettings(
        clickup_api_token=SecretStr(TOKEN), clickup_root_folder_id="", _env_file=None
    )
    assert not off.enabled
    with pytest.raises(ClickUpError):
        ClickUpClient(off)


def test_clickup_enabled_false_switches_it_off_even_with_both_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CLICKUP_ENABLED", raising=False)
    assert settings().enabled
    monkeypatch.setenv("CLICKUP_ENABLED", "false")
    off = settings()
    assert not off.clickup_enabled and not off.enabled
    with pytest.raises(ClickUpError):
        ClickUpClient(off)


def test_an_empty_token_in_the_environment_cannot_switch_it_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Why the explicit switch exists: an empty value counts as unset (``env_ignore_empty``).
    monkeypatch.setenv("CLICKUP_API_TOKEN", "")
    monkeypatch.setenv("CLICKUP_ROOT_FOLDER_ID", ROOT)
    monkeypatch.setenv("CLICKUP_ENABLED", "false")
    monkeypatch.chdir("/")  # no .env here
    assert not ClickUpSettings(_env_file=None).enabled


def test_env_example_documents_the_switch() -> None:
    from importlib.resources import files

    text = files("gtaf_factory.resources").joinpath("env.example").read_text(encoding="utf-8")
    assert "CLICKUP_ENABLED=" in text


def test_a_list_is_always_created_in_the_root_folder() -> None:
    rec = Recorder({("POST", f"/api/v2/folder/{ROOT}/list"): (200, {"id": "9001"})})
    c = client(rec)
    made = c.create_list("my-repo")
    assert made["id"] == "9001"
    assert rec.requests[0].url.path == f"/api/v2/folder/{ROOT}/list"
    assert rec.requests[0].headers["Authorization"] == TOKEN


def test_a_task_can_only_be_created_in_a_list_the_factory_owns() -> None:
    rec = Recorder()
    c = client(rec)
    with pytest.raises(OutOfScope):
        c.create_task("555555", {"name": "x"})
    assert rec.requests == []  # refused before any request went out
    c.allow_list("555555")
    c.create_task("555555", {"name": "x"})
    assert len(rec.requests) == 1


def test_a_task_can_only_be_updated_when_the_factory_created_or_was_given_it() -> None:
    rec = Recorder()
    c = client(rec)
    with pytest.raises(OutOfScope):
        c.update_task("someone-elses-task", {"name": "x"})
    assert rec.requests == []
    c.allow_task("mine1")
    c.update_task("mine1", {"name": "x"})
    assert rec.requests[0].method == "PUT"
    assert rec.requests[0].url.path == "/api/v2/task/mine1"


def test_a_task_the_client_created_may_be_updated() -> None:
    rec = Recorder({("POST", "/api/v2/list/777/task"): (200, {"id": "newtask", "url": "u"})})
    c = client(rec)
    c.allow_list("777")
    c.create_task("777", {"name": "x"})
    c.update_task("newtask", {"name": "y"})
    assert [r.method for r in rec.requests] == ["POST", "PUT"]


@pytest.mark.parametrize("bad", ["../space/1", "12/34", "a b", "", "x" * 41, "1?x=2"])
def test_an_id_that_could_change_the_url_is_refused(bad: str) -> None:
    c = client(Recorder())
    with pytest.raises(OutOfScope):
        c.allow_list(bad)
    with pytest.raises(OutOfScope):
        c.allow_task(bad)


def test_there_is_no_way_to_delete_or_search() -> None:
    names = {n for n in dir(ClickUpClient) if not n.startswith("_")}
    assert not {n for n in names if "delete" in n or "search" in n or "remove" in n}
    assert names >= {
        "get_root",
        "root_lists",
        "get_list",
        "create_list",
        "create_task",
        "update_task",
    }


def test_the_root_answer_must_be_the_configured_folder() -> None:
    rec = Recorder({("GET", f"/api/v2/folder/{ROOT}"): (200, {"id": "999", "lists": []})})
    with pytest.raises(OutOfScope):
        client(rec).get_root()


def test_root_lists_reads_only_the_roots_own_lists() -> None:
    rec = Recorder(
        {
            ("GET", f"/api/v2/folder/{ROOT}"): (
                200,
                {"id": ROOT, "lists": [{"id": "1", "name": "a"}, {"id": "2", "name": "b"}, "junk"]},
            )
        }
    )
    assert client(rec).root_lists() == [{"id": "1", "name": "a"}, {"id": "2", "name": "b"}]
    assert len(rec.requests) == 1


def test_a_list_outside_the_root_folder_is_refused() -> None:
    rec = Recorder({("GET", "/api/v2/list/42"): (200, {"folder": {"id": "other"}})})
    c = client(rec)
    c.allow_list("42")
    with pytest.raises(OutOfScope):
        c.get_list("42")


def test_an_error_never_contains_the_token() -> None:
    rec = Recorder(
        {("PUT", "/api/v2/task/t1"): (401, {"err": "Token invalid", "ECODE": "OAUTH_025"})}
    )
    c = client(rec)
    c.allow_task("t1")
    with pytest.raises(ClickUpError) as caught:
        c.update_task("t1", {"name": "x"})
    assert TOKEN not in str(caught.value)
    assert caught.value.status == 401
    assert "t1" not in str(caught.value)  # ids are not echoed either


def test_a_rate_limit_is_retried_once() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "1"}, json={"err": "slow down"})
        return httpx.Response(200, json={"id": "t1"})

    c = ClickUpClient(settings(), transport=httpx.MockTransport(handler), sleep=lambda _s: None)
    c.allow_task("t1")
    c.update_task("t1", {"name": "x"})
    assert calls["n"] == 2


def test_a_network_failure_is_a_clickup_error_without_details() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom " + TOKEN)

    c = ClickUpClient(settings(), transport=httpx.MockTransport(handler), sleep=lambda _s: None)
    c.allow_task("t1")
    with pytest.raises(ClickUpError) as caught:
        c.update_task("t1", {"name": "x"})
    assert TOKEN not in str(caught.value)


def test_the_body_is_json_and_the_token_is_not_in_it() -> None:
    rec = Recorder()
    c = client(rec)
    c.allow_list("5")
    c.create_task("5", {"name": "n", "markdown_content": "# hi"})
    body = json.loads(rec.requests[0].content)
    assert body == {"name": "n", "markdown_content": "# hi"}


def test_a_subfolder_is_created_with_the_root_as_parent_and_then_owned() -> None:
    rec = Recorder(
        {
            ("GET", f"/api/v2/folder/{ROOT}"): (200, {"id": ROOT, "space": {"id": "555"}}),
            ("POST", "/api/v2/space/555/folder"): (
                200,
                {"id": "801", "parent_folder": {"id": ROOT}},
            ),
        }
    )
    c = client(rec)
    c.create_repo_folder("my-repo")
    post = rec.requests[-1]
    assert json.loads(post.content) == {"name": "my-repo", "parent_folder_id": ROOT}
    c.create_list("Workflows", folder_id="801")  # now owned, so allowed
    assert rec.requests[-1].url.path == "/api/v2/folder/801/list"


def test_a_list_cannot_be_created_in_a_folder_the_factory_does_not_own() -> None:
    rec = Recorder()
    c = client(rec)
    with pytest.raises(OutOfScope):
        c.create_list("x", folder_id="999999")
    with pytest.raises(OutOfScope):
        c.folder_lists("999999")
    assert rec.requests == []


def test_a_folder_placed_outside_the_root_stops_further_folder_creation() -> None:
    rec = Recorder(
        {
            ("GET", f"/api/v2/folder/{ROOT}"): (200, {"id": ROOT, "space": {"id": "555"}}),
            ("POST", "/api/v2/space/555/folder"): (200, {"id": "801"}),  # parent ignored
        }
    )
    c = client(rec)
    with pytest.raises(OutOfScope):
        c.create_repo_folder("a")
    count = len(rec.requests)
    with pytest.raises(OutOfScope):
        c.create_repo_folder("b")
    assert len(rec.requests) == count  # no second request
    with pytest.raises(OutOfScope):
        c.create_list("x", folder_id="801")  # the stray folder is never used
