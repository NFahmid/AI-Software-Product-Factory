"""``GitLabApiClient.latest_pipeline``: the project's own pipeline for a ref, with its jobs."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from gtaf_factory.integrations.gitlab.api_client import GitLabApiClient


class _Obj(SimpleNamespace):
    pass


class _Jobs:
    def __init__(self, jobs: list[dict[str, Any]]) -> None:
        self._jobs = jobs

    def list(self, **_: Any) -> list[_Obj]:
        return [_Obj(attributes=j) for j in self._jobs]


class _Pipelines:
    def __init__(self, pipelines: list[dict[str, Any]], jobs: list[dict[str, Any]]) -> None:
        self._pipelines = pipelines
        self._jobs = jobs
        self.list_kwargs: dict[str, Any] = {}

    def list(self, **kwargs: Any) -> list[_Obj]:
        self.list_kwargs = kwargs
        return [_Obj(attributes=p) for p in self._pipelines]

    def get(self, pipeline_id: int, lazy: bool = False) -> _Obj:
        return _Obj(jobs=_Jobs(self._jobs))


def _client(pipelines: list[dict[str, Any]], jobs: list[dict[str, Any]]) -> tuple[Any, _Pipelines]:
    store = _Pipelines(pipelines, jobs)
    client = GitLabApiClient.__new__(GitLabApiClient)
    client._gl = SimpleNamespace(  # type: ignore[attr-defined]
        projects=SimpleNamespace(get=lambda project_id, lazy=False: _Obj(pipelines=store))
    )
    client._call = lambda name, fn: fn()  # type: ignore[method-assign]
    return client, store


def test_no_pipeline_is_none() -> None:
    client, store = _client([], [])
    assert client.latest_pipeline(1, "feature") is None
    assert store.list_kwargs["ref"] == "feature"
    assert store.list_kwargs["order_by"] == "id" and store.list_kwargs["sort"] == "desc"


def test_a_pipeline_that_ran_no_job_has_no_jobs() -> None:
    client, _ = _client([{"id": 9, "status": "failed", "sha": "a" * 40, "source": "push"}], [])
    info = client.latest_pipeline(1, "feature")
    assert info is not None
    assert (info.pipeline_id, info.status, info.source, info.jobs) == (9, "failed", "push", ())


def test_jobs_are_read() -> None:
    client, _ = _client(
        [{"id": 9, "status": "success"}],
        [{"name": "build-apk", "stage": "build", "status": "success"}],
    )
    info = client.latest_pipeline(1, "feature")
    assert info is not None
    assert [(j.name, j.stage, j.status) for j in info.jobs] == [("build-apk", "build", "success")]
