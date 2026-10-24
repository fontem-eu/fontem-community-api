"""/live over HTTP, and what Studio announces on it."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name

import asyncio
import time

import jwt
import pytest

from src.api.auth import JWT_ALGORITHM, JWT_SECRET
from tests.conftest import _stable_uuid, make_headers, seed_user


@pytest.fixture()
def people(services):
    repo = services["user_repo"]
    return {n: asyncio.run(seed_user(repo, n)) for n in ("owner", "editor", "outsider")}


def _short_lived(name: str, seconds: float) -> dict:
    token = jwt.encode({"sub": name, "exp": int(time.time() + seconds)}, JWT_SECRET,
                       algorithm=JWT_ALGORITHM)
    return {"Authorization": f"Bearer {token}"}


def _shared_project(client, people) -> str:
    oh = make_headers("owner")
    pid = client.post("/studio/projects", json={"name": "Shared"}, headers=oh).json()["id"]
    r = client.post(f"/studio/projects/{pid}/access",
                    json={"email": people["editor"].email, "level": "editor"}, headers=oh)
    assert r.status_code == 201, r.text
    return pid


def _events(services):
    return services["live_repo"].all_events()


# ── the stream ───────────────────────────────────────────────


def test_the_stream_wants_a_token(client):
    assert client.get("/live").status_code == 401
    assert client.get("/live", headers={"Authorization": "Bearer nonsense"}).status_code == 401


def test_the_stream_says_hello_and_ends_with_its_token(client, people):  # pylint: disable=unused-argument
    started = time.monotonic()
    r = client.get("/live", headers=_short_lived("owner", 1.2))
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["cache-control"] == "no-cache"
    assert "event: hello" in r.text and r.text.rstrip().endswith("data: {}")
    assert "event: expired" in r.text
    assert time.monotonic() - started < 10


def test_a_stream_resumed_from_elsewhere_is_told_to_reset(client, people):  # pylint: disable=unused-argument
    headers = {**_short_lived("owner", 1.0), "Last-Event-ID": "4242"}
    r = client.get("/live", headers=headers)
    assert "event: reset" in r.text


def test_a_stream_is_replayed_only_what_its_user_may_see(client, services, people):
    pid = _shared_project(client, people)
    client.post(f"/studio/projects/{pid}/queries", json={"name": "Q"},
                headers=make_headers("editor"))
    mine = client.post("/studio/projects", json={"name": "Private"},
                       headers=make_headers("outsider")).json()["id"]
    r = client.get("/live?since=0", headers=_short_lived("owner", 1.0))
    assert pid in r.text and mine not in r.text
    assert len(_events(services)) >= 3


# ── what Studio announces ────────────────────────────────────


def test_studio_writes_announce_themselves_to_the_projects_people(client, services, people):
    pid = _shared_project(client, people)
    eh = {**make_headers("editor"), "X-Client-Id": "tab-9"}
    qid = client.post(f"/studio/projects/{pid}/queries", json={"name": "Q", "query": "RETURN 1"},
                      headers=eh).json()["id"]
    plid = client.post(f"/studio/projects/{pid}/plots", json={"name": "P"}, headers=eh).json()["id"]
    client.put(f"/studio/projects/{pid}/queries/{qid}", json={"query": "RETURN 2"}, headers=eh)
    client.delete(f"/studio/projects/{pid}/plots/{plid}", headers=eh)

    seen = [(e.entity_type, e.action) for e in _events(services) if e.topic_id == pid]
    assert seen == [("data_project", "created"), ("data_query", "created"),
                    ("data_plot", "created"), ("data_query", "updated"), ("data_plot", "deleted")]
    last = _events(services)[-1]
    assert last.audience == sorted([people["owner"].id, people["editor"].id])
    assert (last.actor_id, last.client_id) == (people["editor"].id, "tab-9")


def test_a_client_id_that_is_not_one_is_dropped(client, services, people):  # pylint: disable=unused-argument
    client.post("/studio/projects", json={"name": "P"},
                headers={**make_headers("owner"), "X-Client-Id": "not a uuid; drop me"})
    assert _events(services)[-1].client_id is None


def test_a_deleted_project_is_announced_to_who_could_see_it(client, services, people):
    pid = _shared_project(client, people)
    assert client.delete(f"/studio/projects/{pid}", headers=make_headers("owner")).status_code == 204
    last = _events(services)[-1]
    assert (last.entity_type, last.action) == ("data_project", "deleted")
    assert people["editor"].id in last.audience


# ── unseen / seen ────────────────────────────────────────────


def test_unseen_lists_what_others_changed_and_seen_clears_it(client, people):
    pid = _shared_project(client, people)
    qid = client.post(f"/studio/projects/{pid}/queries", json={"name": "Q"},
                      headers=make_headers("editor")).json()["id"]
    oh = make_headers("owner")
    items = client.get("/live/unseen?types=data_project", headers=oh).json()["items"]
    assert [(i["entity_type"], i["entity_id"]) for i in items] == [("data_query", qid)]
    assert items[0]["actor_id"] == people["editor"].id

    # The editor made it: nothing unseen for them.
    assert client.get("/live/unseen", headers=make_headers("editor")).json()["items"] == []

    r = client.post("/live/seen", json={"items": [{"entity_type": "data_query", "entity_id": qid}]},
                    headers=oh)
    assert r.status_code == 204
    assert client.get("/live/unseen", headers=oh).json()["items"] == []


def test_marking_seen_is_not_activity(client, services, people):
    pid = _shared_project(client, people)
    before = len(services["activity_repo"].all_events())
    client.post("/live/seen", json={"items": [{"entity_type": "data_project", "entity_id": pid}]},
                headers=make_headers("owner"))
    assert len(services["activity_repo"].all_events()) == before


# ── conflicts ────────────────────────────────────────────────


def test_a_save_over_a_newer_version_is_refused_with_the_newer_one(client, people):
    pid = _shared_project(client, people)
    oh, eh = make_headers("owner"), make_headers("editor")
    q = client.post(f"/studio/projects/{pid}/queries", json={"name": "Q", "query": "RETURN 1"},
                    headers=oh).json()
    # The editor (or the assistant) changes it under the owner's open editor.
    newer = client.put(f"/studio/projects/{pid}/queries/{q['id']}",
                       json={"query": "RETURN 2"}, headers=eh).json()

    stale = client.put(f"/studio/projects/{pid}/queries/{q['id']}",
                       json={"query": "RETURN 3", "base_updated_at": q["updated_at"]}, headers=oh)
    assert stale.status_code == 409
    assert stale.json()["current"]["query"] == "RETURN 2"

    fresh = client.put(f"/studio/projects/{pid}/queries/{q['id']}",
                       json={"query": "RETURN 3", "base_updated_at": newer["updated_at"]}, headers=oh)
    assert fresh.status_code == 200 and fresh.json()["query"] == "RETURN 3"

    # No base: the old behaviour, last write wins — what the assistant does.
    forced = client.put(f"/studio/projects/{pid}/queries/{q['id']}",
                        json={"query": "RETURN 4"}, headers=oh)
    assert forced.status_code == 200


def test_plots_are_checked_the_same_way(client, people):
    pid = _shared_project(client, people)
    oh, eh = make_headers("owner"), make_headers("editor")
    pl = client.post(f"/studio/projects/{pid}/plots", json={"name": "P"}, headers=oh).json()
    client.put(f"/studio/projects/{pid}/plots/{pl['id']}", json={"name": "P2"}, headers=eh)
    stale = client.put(f"/studio/projects/{pid}/plots/{pl['id']}",
                       json={"name": "P3", "base_updated_at": pl["updated_at"]}, headers=oh)
    assert stale.status_code == 409 and stale.json()["current"]["name"] == "P2"


def test_the_stable_uuid_helper_is_what_tokens_resolve_to(people):
    # The tests above compare audiences with seeded ids; this pins why that works.
    assert people["owner"].id == _stable_uuid("owner")
