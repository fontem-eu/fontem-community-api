"""Achievements and guided tours: what earns a badge, who hears of it, and who sees it."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name

import asyncio

import pytest

from src.domain.achievement import CODES, GETTING_STARTED, PUBLIC
from src.infra.memory.mem_achievement_repo import InMemoryAchievementRepository
from src.services import audit_context
from src.services.audit_context import AGENT, AuditContext
from src.services.achievement_service import AchievementService
from src.services.moderation_worker import run_once
from src.services.discussion_moderation import ModerationResult
from tests.conftest import make_headers, seed_user


@pytest.fixture()
def people(services):
    repo = services["user_repo"]
    return {n: asyncio.run(seed_user(repo, n, trust_level="contributor"))
            for n in ("ana", "bea")}


def _codes(services, person) -> list[str]:
    return [a.code for a in asyncio.run(services["achievement_repo"].list(person.id))]


def _story(client, who="ana") -> str:
    r = client.post("/data-stories", json={"title": "Who wins the tenders"},
                    headers=make_headers(who))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _bell(client, who) -> list[dict]:
    return client.get("/notifications", headers=make_headers(who)).json()["items"]


# ── the catalogue ─────────────────────────────────────────────

def test_the_checklist_and_the_public_badges_are_real_codes():
    assert len(set(CODES)) == len(CODES)
    assert len(GETTING_STARTED) == 8
    assert PUBLIC <= set(CODES)


# ── what earns one ────────────────────────────────────────────

def test_a_first_story_is_a_badge_once(client, services, people):
    _story(client)
    _story(client)
    assert _codes(services, people["ana"]) == ["first_story"]


def test_publishing_is_making_a_story_public(client, services, people):
    sid = _story(client)
    client.put(f"/data-stories/{sid}", json={"title": "Still private"},
               headers=make_headers("ana"))
    assert "published_story" not in _codes(services, people["ana"])
    r = client.put(f"/data-stories/{sid}", json={"visibility": "public_auth"},
                   headers=make_headers("ana"))
    assert r.status_code == 200, r.text
    assert "published_story" in _codes(services, people["ana"])


def test_following_a_topic(client, services, people):
    r = client.post("/me/followed-tags", json={"tag": "housing"}, headers=make_headers("ana"))
    assert r.status_code == 201, r.text
    assert _codes(services, people["ana"]) == ["followed_tag"]


def test_a_query_and_a_chart_in_the_studio(client, services, people):
    pid = client.post("/studio/projects", json={"name": "Tenders"},
                      headers=make_headers("ana")).json()["id"]
    assert client.post(f"/studio/projects/{pid}/queries", json={"query": "RETURN 1"},
                       headers=make_headers("ana")).status_code == 201
    assert client.post(f"/studio/projects/{pid}/plots", json={"name": "Bars"},
                       headers=make_headers("ana")).status_code == 201
    assert _codes(services, people["ana"]) == ["studio_query", "studio_chart"]


def test_work_the_assistant_does_is_not_a_badge(client, services, people):
    pid = client.post("/studio/projects", json={"name": "Tenders"},
                      headers=make_headers("ana")).json()["id"]
    token = audit_context.set_current(AuditContext(actor_id=people["ana"].id, actor_kind=AGENT))
    try:
        asyncio.run(services["data_project_svc"].add_query(
            people["ana"].id, pid, "From the assistant", "cypher", "RETURN 1"))
    finally:
        audit_context.reset(token)
    assert _codes(services, people["ana"]) == []


def test_a_readers_flower_is_the_authors_badge(client, services, people):
    sid = _story(client)
    client.put(f"/data-stories/{sid}", json={"visibility": "public_auth"},
               headers=make_headers("ana"))
    client.post(f"/data-stories/{sid}/flowers", headers=make_headers("ana"))
    assert "flower_received" not in _codes(services, people["ana"])
    r = client.post(f"/data-stories/{sid}/flowers", headers=make_headers("bea"))
    assert r.status_code == 200, r.text
    assert "flower_received" in _codes(services, people["ana"])
    assert "flower_received" not in _codes(services, people["bea"])


def test_a_profile_says_who_you_are(client, services, people):
    client.put("/users/me/profile", json={"summary": ""}, headers=make_headers("ana"))
    assert _codes(services, people["ana"]) == []
    client.put("/users/me/profile", json={"summary": "I read budgets."},
               headers=make_headers("ana"))
    assert _codes(services, people["ana"]) == ["profile_complete"]


class _Model:
    def __init__(self, verdict):
        self.verdict = verdict

    async def classify(self, body, *, title="", subject=""):  # pylint: disable=unused-argument
        return ModerationResult(self.verdict, [], "", model="qwen3-4b", ms=5)


def test_a_post_counts_once_it_is_public(client, services, people):
    r = client.post("/discussions", json={
        "entity_type": "company", "entity_id": "gmr-acme",
        "title": "Why the same winner?", "body": "Every bid went to one firm."},
        headers=make_headers("bea"))
    assert r.status_code == 201, r.text
    assert _codes(services, people["bea"]) == []
    asyncio.run(run_once(services["discussion_repo"], services["discussion_svc"], _Model("ok")))
    assert _codes(services, people["bea"]) == ["first_post"]


# ── who hears of it ───────────────────────────────────────────

def test_a_new_badge_rings_the_bell_and_reaches_the_tab_that_earned_it(client, services, people):
    r = client.post("/data-stories", json={"title": "A story"},
                    headers={**make_headers("ana"), "X-Client-Id": "tab-a"})
    assert r.status_code == 201, r.text
    [n] = _bell(client, "ana")
    assert (n["kind"], n["code"], n["read"]) == ("achievement", "first_story", False)
    [event] = [e for e in services["live_repo"].all_events() if e.entity_type == "achievement"]
    # Not marked as tab-a's own change: tab-a did not know it earned anything.
    assert (event.topic_id, event.entity_id, event.audience, event.client_id) == (
        people["ana"].id, "first_story", [people["ana"].id], None)


def test_a_badge_that_cannot_be_stored_does_not_undo_the_story(client, services, people):  # pylint: disable=unused-argument
    class Broken(InMemoryAchievementRepository):
        async def award(self, user_id, code, ref=None):
            raise RuntimeError("table missing")
    services["report_svc"]._achievements = AchievementService(Broken())  # pylint: disable=protected-access
    sid = _story(client)
    assert client.get(f"/data-stories/{sid}", headers=make_headers("ana")).status_code == 200


# ── the endpoints ─────────────────────────────────────────────

def test_onboarding_is_for_the_signed_in(client):
    assert client.get("/users/me/onboarding").status_code == 401
    assert client.put("/users/me/tours/welcome", json={"status": "done"}).status_code == 401


def test_tours_are_remembered_and_can_be_replayed(client, people):  # pylint: disable=unused-argument
    h = make_headers("ana")
    assert client.get("/users/me/onboarding", headers=h).json() == {"achievements": [], "tours": {}}
    assert client.put("/users/me/tours/welcome", json={"status": "skipped"},
                      headers=h).status_code == 204
    assert client.put("/users/me/tours/account", json={"status": "done"},
                      headers=h).status_code == 204
    assert client.get("/users/me/onboarding", headers=h).json()["tours"] == {
        "welcome": "skipped", "account": "done"}
    assert client.delete("/users/me/tours", headers=h).status_code == 204
    assert client.get("/users/me/onboarding", headers=h).json()["tours"] == {}


@pytest.mark.parametrize("tour,body", [
    ("nonsense", {"status": "done"}),
    ("welcome", {"status": "half"}),
])
def test_only_known_tours_and_endings(client, people, tour, body):  # pylint: disable=unused-argument
    r = client.put(f"/users/me/tours/{tour}", json=body, headers=make_headers("ana"))
    assert r.status_code == 422


def test_the_client_reports_what_only_it_can_see(client, services, people):
    h = make_headers("ana")
    assert client.post("/users/me/achievements/searched", headers=h).json() == {"new": True}
    assert client.post("/users/me/achievements/searched", headers=h).json() == {"new": False}
    # The tab already knows; the bell stays quiet.
    assert _bell(client, "ana") == []
    assert _codes(services, people["ana"]) == ["searched"]
    listed = client.get("/users/me/onboarding", headers=h).json()["achievements"]
    assert [a["code"] for a in listed] == ["searched"] and listed[0]["awarded_at"]


def test_the_client_cannot_award_itself_anything_else(client, services, people):
    r = client.post("/users/me/achievements/published_story", headers=make_headers("ana"))
    assert r.status_code == 422
    assert _codes(services, people["ana"]) == []


def test_a_profile_shows_its_public_badges_to_everyone_else(client, people):
    sid = _story(client)
    client.put(f"/data-stories/{sid}", json={"visibility": "public_open"},
               headers=make_headers("ana"))
    client.post("/users/me/achievements/explored_map", headers=make_headers("ana"))
    url = f"/users/{people['ana'].id}/achievements"

    def codes(**kw):
        return sorted(a["code"] for a in client.get(url, **kw).json()["items"])

    assert codes(headers=make_headers("ana")) == ["explored_map", "first_story", "published_story"]
    assert codes(headers=make_headers("bea")) == ["published_story"]
    assert codes() == ["published_story"]


def test_tour_and_badge_bookkeeping_stays_out_of_the_activity_log(client, people):
    h = make_headers("ana")
    client.put("/users/me/tours/welcome", json={"status": "done"}, headers=h)
    client.post("/users/me/achievements/searched", headers=h)
    profile = client.get(f"/users/{people['ana'].id}/profile", headers=h).json()
    assert profile["recent_activity"] == []
