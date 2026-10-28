"""The live stream and the bell, on the paths the first tests left out:
the assistant writing, a stream that falls behind, bans, filters,
investigation audiences, review publishes, translations, moderation that
takes a post back, and the bell's own bookkeeping."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access

import asyncio
import json
import time

import jwt
import pytest

from src.api.auth import JWT_ALGORITHM, JWT_SECRET
from src.api.routers.live import frames
from src.assistant.studio_ops import StudioOps
from src.domain.investigation import Investigation, InvestigationMember
from src.domain.moderation import Sanction
from src.infra.memory.mem_live_source import MemoryLiveSource
from src.services import audit_context
from src.services.audit_context import AGENT, AuditContext
from src.services.discussion_moderation import ModerationResult
from src.services.live_hub import LiveHub
from src.services.moderation_worker import run_once
from tests.conftest import make_headers, seed_user


@pytest.fixture()
def people(services):
    repo = services["user_repo"]
    names = ("owner", "editor", "member", "bea", "caio", "dina", "eva")
    out = {n: asyncio.run(seed_user(repo, n, trust_level="new_user")) for n in names}
    out["mod"] = asyncio.run(seed_user(repo, "mod", trust_level="moderator"))
    # Old hands: each has posted before, so a first post here earns no badge
    # and the bell holds only what these tests are about.
    for person in out.values():
        asyncio.run(services["achievement_repo"].award(person.id, "first_post"))
    return out


def _events(services, **match):
    return [e for e in services["live_repo"].all_events()
            if all(getattr(e, k) == v for k, v in match.items())]


def _project(client, people, share=True) -> str:
    oh = make_headers("owner")
    pid = client.post("/studio/projects", json={"name": "P"}, headers=oh).json()["id"]
    if share:
        client.post(f"/studio/projects/{pid}/access",
                    json={"email": people["editor"].email, "level": "editor"}, headers=oh)
    return pid


# ── the assistant ────────────────────────────────────────────


def test_a_query_the_assistant_adds_is_announced_as_its_work(client, services, people):
    """The write path behind the owner's complaint: StudioOps, as an agent
    turn runs it, through the real service — no browser involved."""
    pid = _project(client, people)
    ops = StudioOps(services["data_project_svc"], people["owner"].id)
    token = audit_context.set_current(AuditContext(
        actor_id=people["owner"].id, actor_kind=AGENT, client_id="tab-of-the-chat"))
    try:
        out = json.loads(asyncio.run(ops.execute(
            "mcp__gmr__studio_add_query",
            {"project_id": pid, "name": "From the assistant", "lang": "cypher",
             "query": "RETURN 1"})))
    finally:
        audit_context.reset(token)
    assert "error" not in out, out
    [event] = _events(services, entity_type="data_query", action="created")
    assert (event.actor_kind, event.actor_id, event.client_id) == (
        "agent", people["owner"].id, "tab-of-the-chat")
    assert sorted(event.audience) == sorted([people["owner"].id, people["editor"].id])
    # The owner did not do it with their own hands: it is news to them too.
    unseen = client.get("/live/unseen", headers=make_headers("owner")).json()["items"]
    assert [(i["entity_type"], i["actor_kind"]) for i in unseen] == [("data_query", "agent")]


def test_an_agent_turn_keeps_the_tab_it_came_from():
    ctx = AuditContext(actor_id="u", client_id="tab-1").derive(actor_kind=AGENT, conversation_id="c")
    assert (ctx.client_id, ctx.actor_kind, ctx.conversation_id) == ("tab-1", AGENT, "c")


# ── the stream ───────────────────────────────────────────────


async def test_a_stream_that_falls_behind_is_told_to_reset(services):
    repo = services["live_repo"]
    svc = services["live_svc"]
    hub = LiveHub(MemoryLiveSource(repo), poll_s=0.05)
    gen = frames(hub, "me", None, expires_at=10**12, heartbeat_s=5)
    try:
        await anext(gen)  # retry
        await anext(gen)  # hello
        sub = next(iter(hub._subs))
        sub.overflowed = True
        await svc.publish("data_project", "p1", "data_query", "q1", "updated", audience=["me"])
        reset = await asyncio.wait_for(anext(gen), 2)
        assert reset.startswith("id: ") and "\nevent: reset\n" in reset
        assert sub.overflowed is False
    finally:
        await gen.aclose()
        await hub.close()


def test_a_banned_user_cannot_open_the_stream(client, services, people):
    asyncio.run(services["user_repo"].add_sanction(
        Sanction(user_id=people["bea"].id, type="ban", reason="e2e")))
    token = jwt.encode({"sub": "bea", "exp": int(time.time() + 30)}, JWT_SECRET,
                       algorithm=JWT_ALGORITHM)
    r = client.get("/live", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401 and "banned" in r.text


def test_unseen_and_seen_ignore_what_they_do_not_track(client, people):
    pid = _project(client, people)
    client.post(f"/studio/projects/{pid}/queries", json={"name": "Q"},
                headers=make_headers("editor"))
    oh = make_headers("owner")
    assert client.get("/live/unseen?types=nonsense", headers=oh).json()["items"] == []
    assert len(client.get("/live/unseen?types=data_project,nonsense", headers=oh).json()["items"]) == 1
    r = client.post("/live/seen", json={"items": [{"entity_type": "notification", "entity_id": "x"}]},
                    headers=oh)
    assert r.status_code == 204
    assert len(client.get("/live/unseen", headers=oh).json()["items"]) == 1
    assert client.get("/live/unseen").status_code == 401


def test_filing_a_project_in_an_investigation_tells_its_members(client, services, people):
    pid = _project(client, people, share=False)
    inv_repo = services["investigation_repo"]
    inv = asyncio.run(inv_repo.create(Investigation(name="Desk", created_by=people["owner"].id)))
    asyncio.run(inv_repo.upsert_member(InvestigationMember(
        investigation_id=inv.id, user_id=people["owner"].id, role="owner")))
    asyncio.run(inv_repo.upsert_member(InvestigationMember(
        investigation_id=inv.id, user_id=people["member"].id, role="viewer")))
    oh = make_headers("owner")
    assert client.post(f"/studio/projects/{pid}/attach", json={"investigation_id": inv.id},
                       headers=oh).status_code in (200, 201, 204)
    attached = _events(services, entity_type="data_project", action="updated")[-1]
    assert people["member"].id in attached.audience

    assert client.post(f"/studio/projects/{pid}/detach", headers=oh).status_code in (200, 201, 204)
    detached = _events(services, entity_type="data_project", action="updated")[-1]
    assert people["member"].id not in detached.audience


# ── stories ──────────────────────────────────────────────────


async def test_publishing_a_review_and_translations_are_announced(services, people):
    svc = services["report_svc"]
    owner = people["owner"].id
    report = await svc.create(owner, "A story")
    first = await svc.save_document(owner, report.id, {"text": "v1"}, None)
    await svc.save_document(owner, report.id, {"text": "v2"}, first.id)
    review = await svc.open_change_review(owner, report.id, "v2", "")
    await svc.publish_change_review(owner, report.id, review.id)
    parts = [e.part for e in _events(services, topic_id=report.id)]
    assert parts == ["content", "content"]

    await svc.upsert_translation(owner, report.id, "pt", "Uma história", None, {"text": "olá"})
    await svc.resolve_translation(owner, report.id, "pt")
    await svc.delete_translation(owner, report.id, "pt")
    parts = [e.part for e in _events(services, topic_id=report.id)]
    assert parts[2:] == ["translation", "translation", "translation"]


# ── the bell ─────────────────────────────────────────────────


OK = ("ok", (), "")


class _Model:
    def __init__(self, *answers):
        self.answers = list(answers)

    async def classify(self, body, *, title="", subject=""):  # pylint: disable=unused-argument
        verdict, categories, reason = self.answers.pop(0)
        return ModerationResult(verdict, list(categories), reason, model="qwen3-4b", ms=5)


def _check(services, *answers):
    model = _Model(*answers)
    for _ in answers:
        asyncio.run(run_once(services["discussion_repo"], services["discussion_svc"], model))


def _thread(client, services, who="owner") -> str:
    r = client.post("/discussions", json={"entity_type": "company", "entity_id": "gmr-acme",
                                          "title": "Same winner", "body": "Why?"},
                    headers=make_headers(who))
    assert r.status_code == 201, r.text
    _check(services, OK)
    return r.json()["id"]


def _comment(client, services, discussion_id, who) -> str:
    r = client.post(f"/discussions/{discussion_id}/posts", json={"body": f"{who} thinks."},
                    headers=make_headers(who))
    assert r.status_code == 201, r.text
    _check(services, OK)
    return r.json()["id"]


def _unread(client, who) -> int:
    return client.get("/notifications/unread", headers=make_headers(who)).json()["unread"]


def test_a_post_a_moderator_blocks_after_publishing_leaves_the_bell(client, services, people):  # pylint: disable=unused-argument
    d = _thread(client, services)
    post = _comment(client, services, d, "bea")
    assert _unread(client, "owner") == 1
    r = client.post(f"/discussions/moderation/posts/{post}", json={"decision": "block"},
                    headers=make_headers("mod"))
    assert r.status_code == 200, r.text
    assert _unread(client, "owner") == 0
    withdrawn = _events(services, entity_type="notification", action="deleted")
    assert withdrawn and people["owner"].id in withdrawn[-1].audience


def test_a_post_held_after_reports_leaves_the_bell(client, services, people):  # pylint: disable=unused-argument
    d = _thread(client, services)
    post = _comment(client, services, d, "bea")
    for who in ("caio", "dina", "eva"):
        r = client.post(f"/discussions/posts/{post}/report", json={"reason": "spam"},
                        headers=make_headers(who))
        assert r.status_code == 200, r.text
    assert _unread(client, "owner") == 0


def test_reading_in_one_tab_tells_the_others(client, services, people):
    d = _thread(client, services)
    _comment(client, services, d, "bea")
    client.post("/notifications/read", json={"all": True},
                headers={**make_headers("owner"), "X-Client-Id": "tab-a"})
    [event] = _events(services, topic_type="user")
    assert (event.entity_type, event.action, event.audience, event.client_id) == (
        "notification", "updated", [people["owner"].id], "tab-a")
    # Nothing left to read: nothing more to tell.
    client.post("/notifications/read", json={"all": True}, headers=make_headers("owner"))
    assert len(_events(services, topic_type="user")) == 1


def test_the_bell_wants_a_token_and_a_real_cursor(client, people):  # pylint: disable=unused-argument
    assert client.get("/notifications").status_code == 401
    assert client.get("/notifications/unread").status_code == 401
    assert client.post("/notifications/read", json={"all": True}).status_code == 401
    r = client.get("/notifications?before=not-a-date|x", headers=make_headers("owner"))
    assert r.status_code == 422
    assert client.post("/notifications/read", json={}, headers=make_headers("owner")).json() == {"unread": 0}
