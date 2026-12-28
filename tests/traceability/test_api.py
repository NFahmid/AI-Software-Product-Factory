"""The read-only traceability endpoints, over the completed workflow from ``conftest.py``."""

from __future__ import annotations

import json
import uuid

import pytest
from fastapi.testclient import TestClient

from gtaf_factory.api.schemas.traceability import TraceNodeResponse
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.traceability import TraceabilityService
from tests.traceability.conftest import HEADERS

T = ArtefactType
NODE_KEYS = set(TraceNodeResponse.model_fields)
FORBIDDEN_KEYS = {
    "content",
    "logs",
    "log",
    "stdout",
    "stderr",
    "patch",
    "diff",
    "prompt",
    "harness",
    "description",
    "token",
    "secret",
    "password",
}


def all_keys(value) -> set[str]:  # type: ignore[no-untyped-def]
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in all_keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in all_keys(v)}
    return set()


def mr_lineage(completed) -> str:  # type: ignore[no-untyped-def]
    return completed.mr_result.artefact_id


# ----- authentication ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/workflows/{wf}/trace",
        "/artefacts/{mr}/trace?direction=upstream",
        "/trace/lookup?mr=7",
        "/trace/lookup?commit=abcdef1",
    ],
)
def test_every_endpoint_refuses_an_unauthenticated_caller(client: TestClient, completed, path):
    url = path.format(wf=completed.workflow_id, mr=mr_lineage(completed))

    assert client.get(url).status_code == 401
    assert client.get(url, headers={"X-Actor-Id": "   "}).status_code == 401


# ----- the workflow's chain ----------------------------------------------------------------------


def test_the_workflow_trace_returns_the_whole_chain(client: TestClient, completed):
    response = client.get(f"/workflows/{completed.workflow_id}/trace", headers=HEADERS)

    assert response.status_code == 200
    body = response.json()
    assert body["workflow_id"] == str(completed.workflow_id)
    assert [it["iteration"] for it in body["iterations"]] == [1, 2, 3]
    assert [len(it["reviews"]) for it in body["iterations"]] == [0, 1, 1]
    assert all(it["commit_sha"] for it in body["iterations"])
    assert body["merge_request"]["display_id"] == "!7"
    assert body["merge_request"]["facts"]["draft"] is True
    assert body["commit_sha"] == body["iterations"][-1]["commit_sha"]
    assert body["stories"][0]["display_id"] == "US-001"
    types = [n["type"] for n in body["ordered"]]
    assert types[0] == "RESEARCH" and types[-1] == "MERGE_REQUEST"
    assert body["integrity"] == {"ok": True, "problems": []}


def test_nodes_carry_ids_versions_producers_timestamps_and_status(client: TestClient, completed):
    body = client.get(f"/workflows/{completed.workflow_id}/trace", headers=HEADERS).json()

    for node in body["ordered"]:
        assert set(node) == NODE_KEYS
        uuid.UUID(node["artefact_id"])
        assert node["version"] >= 1 and node["status"] and node["produced_by"]
        assert node["created_at"]
    producers = {n["type"]: n["produced_by"] for n in body["ordered"]}
    assert producers["MERGE_REQUEST"] == "merge_request_step"
    assert any(n["model_provider"] for n in body["ordered"])  # who/what model made it


def test_no_content_log_diff_or_prompt_can_be_returned(client: TestClient, completed):
    chain = client.get(f"/workflows/{completed.workflow_id}/trace", headers=HEADERS).json()
    mr = client.get(f"/artefacts/{mr_lineage(completed)}/trace", headers=HEADERS).json()
    lookup = client.get("/trace/lookup?mr=7", headers=HEADERS).json()

    for body in (chain, mr, lookup):
        assert not (all_keys(body) & FORBIDDEN_KEYS)
        text = json.dumps(body)
        assert "SECRET-REASONING" not in text and "app.py" not in text  # no review text, no diff


def test_an_unknown_workflow_is_a_404_and_a_malformed_id_a_422(client: TestClient):
    assert client.get(f"/workflows/{uuid.uuid4()}/trace", headers=HEADERS).status_code == 404
    assert client.get("/workflows/not-a-uuid/trace", headers=HEADERS).status_code == 422


# ----- one artefact, either direction -----------------------------------------------------------


def test_upstream_from_the_merge_request_reaches_the_research(client: TestClient, completed):
    response = client.get(
        f"/artefacts/{mr_lineage(completed)}/trace?direction=upstream", headers=HEADERS
    )

    body = response.json()
    assert response.status_code == 200 and body["direction"] == "upstream"
    assert body["start"]["type"] == "MERGE_REQUEST" and body["nodes"][0]["depth"] == 0
    assert [r["type"] for r in body["roots"]] == ["RESEARCH"]
    assert body["missing"] == [] and body["cycles"] == [] and body["truncated"] is False
    assert {n["node"]["type"] for n in body["nodes"]} >= {"RESEARCH", "USER_STORY", "DESIGN"}
    assert all(e["resolution"] in {"pinned", "timeline", "latest"} for e in body["edges"])


def test_upstream_is_the_default_direction(client: TestClient, completed):
    body = client.get(f"/artefacts/{mr_lineage(completed)}/trace", headers=HEADERS).json()

    assert body["direction"] == "upstream"


def test_downstream_from_the_research_reaches_the_merge_request(client: TestClient, completed):
    research = completed.env.artefacts(T.RESEARCH)[0]

    response = client.get(
        f"/artefacts/{research.artefact_id}/trace?direction=downstream", headers=HEADERS
    )

    body = response.json()
    assert response.status_code == 200 and body["direction"] == "downstream"
    assert "MERGE_REQUEST" in {n["node"]["type"] for n in body["nodes"]}


def test_a_named_version_is_traced_instead_of_the_latest(client: TestClient, completed):
    review = completed.env.artefacts(T.REVIEW_REPORT)[0]

    latest = client.get(f"/artefacts/{review.artefact_id}/trace", headers=HEADERS).json()
    first = client.get(f"/artefacts/{review.artefact_id}/trace?version=1", headers=HEADERS).json()

    assert latest["start"]["version"] == 2 and first["start"]["version"] == 1


def test_a_row_id_is_accepted_and_names_that_version(client: TestClient, completed):
    chain = TraceabilityService(completed.db).get_full_chain(completed.workflow_id)
    review_v1 = chain.iterations[1].reviews[0]

    body = client.get(f"/artefacts/{review_v1.row_id}/trace", headers=HEADERS).json()

    assert body["start"]["version"] == 1
    assert body["start"]["artefact_id"] == str(review_v1.artefact_id)


def test_max_depth_truncates_and_says_so(client: TestClient, completed):
    body = client.get(
        f"/artefacts/{mr_lineage(completed)}/trace?max_depth=1", headers=HEADERS
    ).json()

    assert body["truncated"] is True and max(n["depth"] for n in body["nodes"]) == 1


def test_unknown_ids_and_bad_parameters(client: TestClient, completed):
    mr = mr_lineage(completed)

    assert client.get(f"/artefacts/{uuid.uuid4()}/trace", headers=HEADERS).status_code == 404
    assert client.get(f"/artefacts/{mr}/trace?version=99", headers=HEADERS).status_code == 404
    assert client.get(f"/artefacts/{mr}/trace?version=0", headers=HEADERS).status_code == 422
    assert (
        client.get(f"/artefacts/{mr}/trace?direction=sideways", headers=HEADERS).status_code == 422
    )
    assert client.get("/artefacts/nope/trace", headers=HEADERS).status_code == 422


# ----- lookup by what GitLab shows ---------------------------------------------------------


def test_lookup_by_commit_finds_the_workflow(client: TestClient, completed):
    sha = TraceabilityService(completed.db).get_full_chain(completed.workflow_id).commit_sha
    assert sha

    body = client.get(f"/trace/lookup?commit={sha}", headers=HEADERS).json()

    assert body["query"] == {"commit": sha}
    assert {m["artefact"]["type"] for m in body["matches"]} == {"ENGINEERING_RUN", "MERGE_REQUEST"}
    assert {m["workflow_id"] for m in body["matches"]} == {str(completed.workflow_id)}
    assert all(
        m["trace_path"] == f"/workflows/{completed.workflow_id}/trace" for m in body["matches"]
    )


def test_lookup_by_a_short_commit_prefix(client: TestClient, completed):
    sha = TraceabilityService(completed.db).get_full_chain(completed.workflow_id).commit_sha
    assert sha

    body = client.get(f"/trace/lookup?commit={sha[:9]}", headers=HEADERS).json()

    assert body["matches"]


def test_lookup_by_mr_iid_and_url_leads_to_the_workflow(client: TestClient, completed):
    by_iid = client.get("/trace/lookup?mr=7", headers=HEADERS).json()
    by_url = client.get(
        "/trace/lookup", params={"mr_url": completed.mr_result.url}, headers=HEADERS
    ).json()

    for body in (by_iid, by_url):
        (match,) = body["matches"]
        assert match["workflow_id"] == str(completed.workflow_id)
        assert match["artefact"]["facts"]["mr_iid"] == 7


def test_lookup_of_something_unknown_is_an_empty_match_not_an_error(client: TestClient, completed):
    assert client.get("/trace/lookup?mr=424242", headers=HEADERS).json()["matches"] == []
    assert client.get(f"/trace/lookup?commit={'0' * 40}", headers=HEADERS).json()["matches"] == []


@pytest.mark.parametrize(
    "query",
    [
        "",  # nothing given
        "?commit=abcdef1&mr=7",  # two given
        "?mr=7&mr_url=http://x/y",
        "?commit=zzzzzzz",  # not hex
        "?commit=abc",  # too short
        "?mr=0",
        "?mr=abc",
        "?commit=a'%3B%20DROP%20TABLE%20artefacts%3B--",
    ],
)
def test_lookup_needs_exactly_one_well_formed_identifier(client: TestClient, completed, query):
    assert client.get(f"/trace/lookup{query}", headers=HEADERS).status_code == 422
