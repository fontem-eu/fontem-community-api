"""The bell: who is told about a discussion post, why, and when it is taken back."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name

import asyncio

import pytest

from src.services.discussion_moderation import ModerationResult
from src.services.moderation_worker import run_once
from tests.conftest import make_headers, seed_user

OK = ("ok", (), "")
REVIEW = ("review", ("accusation",), "Acusa uma pessoa de um crime.")


class _Model:
    def __init__(self, *answers):
        self.answers = list(answers)

    async def classify(self, body, *, title="", subject=""):  # pylint: disable=unused-argument
        verdict, categories, reason = self.answers.pop(0)
        return ModerationResult(verdict, list(categories), reason, model="qwen3-4b", ms=5)


def _check(services, *answers) -> None:
    model = _Model(*answers)
    for _ in answers:
        asyncio.run(run_once(services["discussion_repo"], services["discussion_svc"], model))


@pytest.fixture()
def people(services):
    repo = services["user_repo"]
    names = ("ana", "bea", "caio", "dina", "eva")
    out = {n: asyncio.run(seed_user(repo, n, trust_level="new_user")) for n in names}
    out["mod"] = asyncio.run(seed_user(repo, "mod", trust_level="moderator"))
    # Old hands: each has posted and written a story before, so doing it here
    # earns no badge and the bell holds only what these tests are about.
    for person in out.values():
        for code in ("first_post", "first_story"):
            asyncio.run(services["achievement_repo"].award(person.id, code))
    return out


def _thread(client, services, who="ana", **kw) -> str:
    r = client.post("/discussions", json={
        "entity_type": kw.get("entity_type", "company"),
        "entity_id": kw.get("entity_id", "gmr-acme"),
        "title": "Why the same winner?", "body": "Every bid went to one firm."},
        headers=make_headers(who))
    assert r.status_code == 201, r.text
    _check(services, OK)
    return r.json()["id"]


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def _comment(client, services, discussion_id, who, reply_to=None, verdict=OK) -> str:
    body = {"body": f"{who} has a thought."}
    if reply_to:
        body["reply_to"] = reply_to
    r = client.post(f"/discussions/{discussion_id}/posts", json=body, headers=make_headers(who))
    assert r.status_code == 201, r.text
    _check(services, verdict)
    return r.json()["id"]


def _bell(client, who) -> dict:
    return client.get("/notifications", headers=make_headers(who)).json()


def _reasons(client, who) -> list[str]:
    return [n["reason"] for n in _bell(client, who)["items"]]


def test_a_comment_reaches_the_starter_and_not_its_author(client, services, people):  # pylint: disable=unused-argument
    d = _thread(client, services)
    _comment(client, services, d, "bea")
    bell = _bell(client, "ana")
    assert bell["unread"] == 1
    [n] = bell["items"]
    assert (n["reason"], n["discussion_id"], n["actor"]["name"]) == ("your_discussion", d, "bea")
    assert n["title"] == "Why the same winner?" and n["excerpt"] == "bea has a thought."
    assert n["read"] is False
    assert _bell(client, "bea")["items"] == []


def test_each_reader_is_told_once_for_the_strongest_reason(client, services, people):  # pylint: disable=unused-argument
    d = _thread(client, services)
    bea = _comment(client, services, d, "bea")
    _comment(client, services, d, "caio")
    assert _reasons(client, "bea") == ["joined_discussion"]

    _comment(client, services, d, "dina", reply_to=bea)
    assert _reasons(client, "bea") == ["reply_to_you", "joined_discussion"]
    assert _reasons(client, "ana")[0] == "your_discussion"
    assert _reasons(client, "caio")[0] == "joined_discussion"


def test_following_without_commenting_is_enough_and_unfollowing_mutes(client, services, people):  # pylint: disable=unused-argument
    d = _thread(client, services)
    client.post(f"/discussions/{d}/follow", headers=make_headers("eva"))
    client.post(f"/discussions/{d}/follow", headers=make_headers("ana"))  # unfollow
    _comment(client, services, d, "bea")
    assert _reasons(client, "eva") == ["following"]
    assert _reasons(client, "ana") == []


def test_nothing_is_announced_before_it_is_public(client, services, people):
    d = _thread(client, services)
    held = _comment(client, services, d, "bea", verdict=REVIEW)
    assert _bell(client, "ana")["items"] == []

    r = client.post(f"/discussions/moderation/posts/{held}", json={"decision": "publish"},
                    headers=make_headers("mod"))
    assert r.status_code == 200, r.text
    assert _reasons(client, "ana") == ["your_discussion"]
    assert people["mod"].id  # the moderator is nobody's actor here


def test_a_post_that_stops_being_public_leaves_the_bell(client, services, people):  # pylint: disable=unused-argument
    d = _thread(client, services)
    post = _comment(client, services, d, "bea")
    assert _bell(client, "ana")["unread"] == 1
    assert client.delete(f"/discussions/posts/{post}", headers=make_headers("bea")).status_code == 200
    bell = _bell(client, "ana")
    assert bell["items"] == [] and bell["unread"] == 0


def test_a_new_discussion_on_a_story_reaches_its_owner_and_editors(client, services, people):
    s = services
    story = asyncio.run(s["report_svc"].create(people["ana"].id, "A story", None))
    story.visibility = "public_open"
    asyncio.run(s["report_repo"].update(story))
    asyncio.run(s["permission_repo"].set_user_access(story.id, people["caio"].id, "editor"))
    asyncio.run(s["permission_repo"].set_user_access(story.id, people["dina"].id, "viewer"))

    d = _thread(client, services, who="bea", entity_type="story", entity_id=story.id)
    assert _reasons(client, "ana") == ["story_discussion"]
    assert _reasons(client, "caio") == ["story_discussion"]
    assert _reasons(client, "dina") == []
    [n] = _bell(client, "ana")["items"]
    assert (n["is_opening"], n["entity_type"], n["entity_id"], n["discussion_id"]) == (
        True, "story", story.id, d)


def test_the_owner_starting_a_discussion_on_their_story_is_not_told_of_it(client, services, people):
    s = services
    story = asyncio.run(s["report_svc"].create(people["ana"].id, "Mine", None))
    story.visibility = "public_open"
    asyncio.run(s["report_repo"].update(story))
    _thread(client, services, who="ana", entity_type="story", entity_id=story.id)
    assert _bell(client, "ana")["items"] == []


def test_reading_them(client, services, people):  # pylint: disable=unused-argument
    d1 = _thread(client, services)
    d2 = _thread(client, services, entity_type="authority", entity_id="auth-lisboa")
    for who in ("bea", "caio"):
        _comment(client, services, d1, who)
    _comment(client, services, d2, "bea")
    ah = make_headers("ana")
    assert client.get("/notifications/unread", headers=ah).json() == {"unread": 3}

    r = client.post("/notifications/read", json={"discussion_id": d1}, headers=ah)
    assert r.json() == {"unread": 1}
    first = client.get("/notifications?limit=2", headers=ah).json()
    assert len(first["items"]) == 2 and first["next"]
    rest = client.get("/notifications", params={"before": first["next"]}, headers=ah).json()
    assert len(rest["items"]) == 1 and rest["next"] is None

    one = [n["id"] for n in first["items"] + rest["items"] if not n["read"]]
    assert client.post("/notifications/read", json={"ids": one}, headers=ah).json() == {"unread": 0}
    assert client.post("/notifications/read", json={"all": True}, headers=ah).json() == {"unread": 0}


def test_marking_read_is_not_activity(client, services, people):  # pylint: disable=unused-argument
    d = _thread(client, services)
    _comment(client, services, d, "bea")
    before = len(services["activity_repo"].all_events())
    client.post("/notifications/read", json={"all": True}, headers=make_headers("ana"))
    assert len(services["activity_repo"].all_events()) == before


def test_the_bell_rings_on_the_live_stream(client, services, people):
    d = _thread(client, services)
    post = _comment(client, services, d, "bea")
    rang = [e for e in services["live_repo"].all_events() if e.entity_type == "notification"]
    assert [(e.topic_type, e.topic_id, e.entity_id, e.action) for e in rang] == [
        ("discussion", d, post, "created")]
    assert rang[0].audience == [people["ana"].id]


def test_a_bell_that_fails_does_not_undo_the_moderation(client, services, people):  # pylint: disable=unused-argument
    class Broken:
        async def post_published(self, post):
            raise RuntimeError("bell down")

        async def post_withdrawn(self, post):
            raise RuntimeError("bell down")

    services["discussion_svc"]._notifications = Broken()  # pylint: disable=protected-access
    d = _thread(client, services)
    post = _comment(client, services, d, "bea")
    thread = client.get(f"/discussions/{d}", headers=make_headers("caio")).json()
    assert post in [p["id"] for p in thread["posts"]]
