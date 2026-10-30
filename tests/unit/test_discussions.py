"""Discussions over HTTP, with the moderation worker run by hand.

Every post starts pending; ``_check`` runs one step of the worker with a
scripted model, as the Deployment does in a loop.
"""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from src.domain.moderation import Sanction
from src.services import discussion_service as ds
from src.services.discussion_moderation import ModerationError, ModerationResult
from src.services.moderation_worker import run_once, subject_of
from tests.conftest import _stable_uuid, make_headers, seed_user


class _Model:
    """The moderation model, scripted: each check pops the next answer."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked: list[dict] = []

    async def classify(self, body, *, title="", subject=""):
        self.asked.append({"body": body, "title": title, "subject": subject})
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        verdict, categories, reason = answer
        return ModerationResult(verdict, list(categories), reason, model="qwen3-4b", ms=5)


def _check(services, *answers) -> _Model:
    model = _Model(*answers)
    for _ in answers:
        asyncio.run(run_once(services["discussion_repo"], services["discussion_svc"], model))
    return model


OK = ("ok", (), "")
BLOCK = ("block", ("insult",), "Insulta uma pessoa.")
REVIEW = ("review", ("accusation",), "Acusa uma pessoa de um crime.")


@pytest.fixture()
def people(services):
    repo = services["user_repo"]
    return {
        "ana": asyncio.run(seed_user(repo, "ana", trust_level="new_user")),
        "bea": asyncio.run(seed_user(repo, "bea", trust_level="new_user")),
        "caio": asyncio.run(seed_user(repo, "caio", trust_level="new_user")),
        "dina": asyncio.run(seed_user(repo, "dina", trust_level="new_user")),
        "mod": asyncio.run(seed_user(repo, "mod", trust_level="moderator")),
    }


def _h(name):
    return make_headers(name)


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def _start(client, who="ana", entity_type="company", entity_id="gmr-acme",
           title="Why the same winner?", body="Every bid went to one firm."):
    return client.post("/discussions", json={"entity_type": entity_type, "entity_id": entity_id,
                                             "title": title, "body": body}, headers=_h(who))


def _published(client, services, **kwargs) -> dict:
    created = _start(client, **kwargs)
    assert created.status_code == 201, created.text
    _check(services, OK)
    return created.json()


# ── starting a discussion ────────────────────────────────────


def test_a_new_discussion_waits_for_its_check(client, services, people):  # pylint: disable=unused-argument
    r = _start(client)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "pending"
    assert body["entity_label"] == "ACME Construções, S.A."
    assert body["posts"][0]["status"] == "pending"
    assert body["posts"][0]["is_opening"] is True

    # Nobody else sees it yet; its author does.
    anon = client.get("/discussions", params={"entity_type": "company", "entity_id": "gmr-acme"})
    assert anon.json()["items"] == []
    mine = client.get("/discussions", params={"entity_type": "company", "entity_id": "gmr-acme"},
                      headers=_h("ana"))
    assert [d["status"] for d in mine.json()["items"]] == ["pending"]
    assert client.get(f"/discussions/{body['id']}").status_code == 404


def test_a_checked_discussion_is_public(client, services, people):  # pylint: disable=unused-argument
    created = _start(client).json()
    model = _check(services, OK)
    assert model.asked[0]["title"] == "Why the same winner?"
    assert model.asked[0]["subject"] == 'company "ACME Construções, S.A."'

    r = client.get(f"/discussions/{created['id']}")
    assert r.status_code == 200
    thread = r.json()
    assert thread["status"] == "published"
    assert thread["posts"][0]["body"] == "Every bid went to one firm."
    assert thread["can"] == {"post": False, "voice": False, "report": False, "moderate": False}
    listed = client.get("/discussions", params={"entity_type": "company", "entity_id": "gmr-acme"})
    assert [d["title"] for d in listed.json()["items"]] == ["Why the same winner?"]
    assert listed.json()["items"][0]["author"]["name"] == "ana"


def test_reading_needs_no_account_but_posting_does(client, services, people):  # pylint: disable=unused-argument
    assert client.post("/discussions", json={"entity_type": "company", "entity_id": "gmr-acme",
                                             "title": "Hello", "body": "x"}).status_code in (401, 403)
    assert client.get("/discussions/posting-status").status_code in (401, 403)


def test_an_unverified_account_cannot_post(client, services):
    asyncio.run(seed_user(services["user_repo"], "newbie", trust_level="new_user",
                          email_verified=False))
    assert _start(client, who="newbie").status_code == 403


def test_a_muted_account_cannot_post_but_can_give_a_voice(client, services, people):
    thread = _published(client, services)
    asyncio.run(services["user_repo"].add_sanction(Sanction(
        user_id=people["bea"].id, type="mute", reason="t", applied_by=people["mod"].id,
        expires_at=datetime.now(timezone.utc) + timedelta(days=1))))
    assert _start(client, who="bea").status_code == 403
    assert client.post(f"/discussions/{thread['id']}/voice", headers=_h("bea")).status_code == 200


@pytest.mark.parametrize("entity_type, entity_id, status", [
    ("company", "gmr-nobody", 404),
    ("company", "down", 503),
    ("planet", "earth", 400),
    ("story", "not-a-uuid", 404),
])
def test_the_entity_must_exist(client, people, entity_type, entity_id, status):  # pylint: disable=unused-argument
    assert _start(client, entity_type=entity_type, entity_id=entity_id).status_code == status


@pytest.mark.parametrize("title, body", [("", "x"), ("ab", "x"), ("Fine title", ""),
                                         ("Fine title", "x" * 5001)])
def test_empty_or_oversized_text_is_refused(client, people, title, body):  # pylint: disable=unused-argument
    assert _start(client, title=title, body=body).status_code in (400, 422)


def test_a_title_with_markup_is_refused(client, people):  # pylint: disable=unused-argument
    assert _start(client, title="<script>alert(1)</script>").status_code == 422


# ── stories ──────────────────────────────────────────────────


def _story(services, owner, visibility):
    report = asyncio.run(services["report_svc"].create(owner.id, "A story", None))
    report.visibility = visibility
    asyncio.run(services["report_repo"].update(report))
    return report.id


def test_a_story_discussion_follows_the_storys_visibility(client, services, people):
    open_story = _story(services, people["ana"], "public_open")
    walled = _story(services, people["ana"], "public_auth")
    private = _story(services, people["ana"], "private")

    assert _start(client, entity_type="story", entity_id=private).status_code == 404
    on_walled = _start(client, entity_type="story", entity_id=walled)
    assert on_walled.status_code == 201
    on_open = _start(client, who="bea", entity_type="story", entity_id=open_story)
    _check(services, OK, OK)

    assert client.get(f"/discussions/{on_open.json()['id']}").status_code == 200
    # Login-walled: anonymous readers see neither the thread nor the list.
    assert client.get(f"/discussions/{on_walled.json()['id']}").status_code == 404
    assert client.get("/discussions", params={"entity_type": "story",
                                              "entity_id": walled}).status_code == 404
    assert client.get(f"/discussions/{on_walled.json()['id']}", headers=_h("caio")).status_code == 200
    recent = client.get("/discussions/recent").json()["items"]
    assert [d["id"] for d in recent] == [on_open.json()["id"]]


# ── blocked, held, failed ────────────────────────────────────


def test_a_blocked_post_tells_its_author_why_and_no_one_else(client, services, people):  # pylint: disable=unused-argument
    created = _start(client, body="o presidente é um porco").json()
    _check(services, BLOCK)
    opening = created["posts"][0]["id"]

    mine = client.get(f"/discussions/posts/{opening}", headers=_h("ana")).json()
    assert mine["status"] == "blocked"
    assert mine["moderation"] == {"categories": ["insult"], "reason": "Insulta uma pessoa.",
                                  "by_moderator": False}
    assert mine["can_appeal"] is True
    assert client.get(f"/discussions/posts/{opening}", headers=_h("bea")).status_code == 404
    assert client.get(f"/discussions/{created['id']}").status_code == 404


def test_a_block_starts_a_cooldown(client, services, people):  # pylint: disable=unused-argument
    _start(client)
    _check(services, BLOCK)
    status = client.get("/discussions/posting-status", headers=_h("ana")).json()
    assert status["can_post"] is False
    assert status["reason"] == "cooldown"
    assert status["strikes"] == 1

    again = _start(client, title="Trying again")
    assert again.status_code == 429
    assert again.json()["reason"] == "cooldown"
    assert again.json()["cooldown_until"]
    assert 0 < int(again.headers["Retry-After"]) <= 15 * 60
    # Someone else is not affected.
    assert _start(client, who="bea").status_code == 201


def test_the_cooldown_ladder_lengthens_with_each_block():
    t = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
    assert ds.cooldown_until([]) is None
    assert ds.cooldown_until([t]) == t + timedelta(minutes=15)
    assert ds.cooldown_until([t - timedelta(hours=5), t]) == t + timedelta(hours=2)
    assert ds.cooldown_until([t - timedelta(days=2)] * 3 + [t]) == t + timedelta(hours=24)


def test_an_overturned_block_no_longer_counts(client, services, people):  # pylint: disable=unused-argument
    created = _start(client).json()
    _check(services, BLOCK)
    opening = created["posts"][0]["id"]
    decided = client.post(f"/discussions/moderation/posts/{opening}",
                          json={"decision": "publish"}, headers=_h("mod"))
    assert decided.status_code == 200
    assert client.get("/discussions/posting-status", headers=_h("ana")).json()["can_post"] is True


def test_three_posts_waiting_is_the_limit(client, services, people):  # pylint: disable=unused-argument
    for i in range(ds.MAX_PENDING):
        assert _start(client, title=f"Question {i}").status_code == 201
    r = _start(client, title="One more")
    assert r.status_code == 429
    assert r.json()["reason"] == "pending"


def test_an_uncertain_check_holds_the_post_for_a_moderator(client, services, people):  # pylint: disable=unused-argument
    created = _start(client, body="O diretor X rouba dinheiro").json()
    _check(services, REVIEW)
    opening = created["posts"][0]["id"]
    assert client.get(f"/discussions/posts/{opening}", headers=_h("ana")).json()["status"] == "held"
    # Holding is not a strike.
    assert client.get("/discussions/posting-status", headers=_h("ana")).json()["strikes"] == 0

    queue = client.get("/discussions/moderation/queue", headers=_h("mod"))
    assert queue.status_code == 200
    [item] = queue.json()["items"]
    assert item["post"]["id"] == opening
    assert item["post"]["review"]["check"]["verdict"] == "review"
    assert item["discussion"]["title"] == "Why the same winner?"

    client.post(f"/discussions/moderation/posts/{opening}", json={"decision": "publish"},
                headers=_h("mod"))
    assert client.get(f"/discussions/{created['id']}").json()["status"] == "published"
    assert client.get("/discussions/moderation/queue", headers=_h("mod")).json()["items"] == []


def test_only_moderators_see_the_queue(client, people):  # pylint: disable=unused-argument
    assert client.get("/discussions/moderation/queue", headers=_h("ana")).status_code == 403


def test_a_model_that_keeps_failing_hands_the_post_to_a_person(client, services, people):  # pylint: disable=unused-argument
    created = _start(client).json()
    opening = created["posts"][0]["id"]
    repo = services["discussion_repo"]
    model = _Model(*[ModerationError("timeout")] * ds.MAX_ATTEMPTS)
    for attempt in range(1, ds.MAX_ATTEMPTS + 1):
        # The retry waits; make it due now, as time passing would.
        repo._next_attempt[opening] = datetime.now(timezone.utc)  # pylint: disable=protected-access
        asyncio.run(run_once(repo, services["discussion_svc"], model))
        post = client.get(f"/discussions/posts/{opening}", headers=_h("ana")).json()
        expected = "held" if attempt == ds.MAX_ATTEMPTS else "pending"
        assert post["status"] == expected
    assert client.get(f"/discussions/{created['id']}").status_code == 404


def test_a_failed_check_is_retried_later_not_at_once(client, services, people):  # pylint: disable=unused-argument
    _start(client)
    _check(services, ModerationError("timeout"))
    # Nothing is due: the next run finds no work rather than retrying hot.
    assert asyncio.run(run_once(services["discussion_repo"], services["discussion_svc"],
                                _Model())) is False


# ── appeals ──────────────────────────────────────────────────


def test_an_appeal_goes_to_a_moderator_once(client, services, people):  # pylint: disable=unused-argument
    created = _start(client).json()
    _check(services, BLOCK)
    opening = created["posts"][0]["id"]
    r = client.post(f"/discussions/posts/{opening}/appeal", json={"note": "It was about the policy."},
                    headers=_h("ana"))
    assert r.status_code == 200
    assert r.json()["status"] == "held"
    assert r.json()["appealed"] is True
    # Appealing does not lift the cooldown.
    assert client.get("/discussions/posting-status", headers=_h("ana")).json()["reason"] == "cooldown"

    queue = client.get("/discussions/moderation/queue", headers=_h("mod")).json()
    assert queue["items"][0]["post"]["review"]["appeal"] == "It was about the policy."
    client.post(f"/discussions/moderation/posts/{opening}",
                json={"decision": "block", "reason": "Still an insult."}, headers=_h("mod"))
    after = client.get(f"/discussions/posts/{opening}", headers=_h("ana")).json()
    assert after["moderation"]["reason"] == "Still an insult."
    assert after["moderation"]["by_moderator"] is True
    assert after["can_appeal"] is False
    again = client.post(f"/discussions/posts/{opening}/appeal", json={"note": "Please"},
                        headers=_h("ana"))
    assert again.status_code == 409


def test_only_the_author_can_appeal_and_only_a_blocked_post(client, services, people):  # pylint: disable=unused-argument
    created = _start(client).json()
    opening = created["posts"][0]["id"]
    assert client.post(f"/discussions/posts/{opening}/appeal", json={"note": "x"},
                       headers=_h("ana")).status_code == 400
    _check(services, BLOCK)
    assert client.post(f"/discussions/posts/{opening}/appeal", json={"note": "x"},
                       headers=_h("bea")).status_code == 404


# ── comments ─────────────────────────────────────────────────


def _comment(client, thread_id, who, body="Agreed.", reply_to=None):
    payload = {"body": body}
    if reply_to:
        payload["reply_to"] = reply_to
    return client.post(f"/discussions/{thread_id}/posts", json=payload, headers=_h(who))


def test_comments_and_one_level_of_replies(client, services, people):  # pylint: disable=unused-argument
    thread = _published(client, services)
    opening = thread["posts"][0]["id"]
    first = _comment(client, thread["id"], "bea").json()
    _check(services, OK)
    reply = _comment(client, thread["id"], "caio", "Me too.", reply_to=first["id"]).json()
    _check(services, OK)
    nested = _comment(client, thread["id"], "dina", "And me.", reply_to=reply["id"]).json()
    on_opening = _comment(client, thread["id"], "dina", "Plain.", reply_to=opening).json()
    model = _check(services, OK, OK)
    assert 'in the thread "Why the same winner?"' in model.asked[0]["subject"]

    assert reply["reply_to"] == first["id"]
    assert nested["reply_to"] == first["id"]  # a reply to a reply joins its parent
    assert on_opening["reply_to"] is None
    shown = client.get(f"/discussions/{thread['id']}").json()
    assert [p["author"]["name"] for p in shown["posts"]] == ["ana", "bea", "caio", "dina", "dina"]
    assert shown["comments"] == 4


def test_a_pending_comment_is_seen_only_by_its_author(client, services, people):  # pylint: disable=unused-argument
    thread = _published(client, services)
    _comment(client, thread["id"], "bea", "Waiting")
    assert len(client.get(f"/discussions/{thread['id']}").json()["posts"]) == 1
    mine = client.get(f"/discussions/{thread['id']}", headers=_h("bea")).json()["posts"]
    assert [p["status"] for p in mine] == ["published", "pending"]


def test_no_comments_on_an_unchecked_discussion(client, services, people):  # pylint: disable=unused-argument
    thread = _start(client).json()
    assert _comment(client, thread["id"], "ana").status_code == 400


# ── voices ───────────────────────────────────────────────────


def test_a_voice_toggles_and_orders_the_list(client, services, people):  # pylint: disable=unused-argument
    quiet = _published(client, services, title="Quiet one")
    loud = _published(client, services, who="bea", title="Loud one")
    for who in ("caio", "dina"):
        r = client.post(f"/discussions/{loud['id']}/voice", headers=_h(who))
        assert r.status_code == 200
    assert r.json() == {"voices": 2, "voiced": True}
    assert client.post(f"/discussions/{loud['id']}/voice", headers=_h("dina")).json() == {
        "voices": 1, "voiced": False}

    listed = client.get("/discussions", params={"entity_type": "company", "entity_id": "gmr-acme"},
                        headers=_h("caio")).json()["items"]
    assert [d["id"] for d in listed] == [loud["id"], quiet["id"]]
    assert listed[0]["voiced"] is True
    recent = client.get("/discussions", params={"entity_type": "company", "entity_id": "gmr-acme",
                                                 "sort": "recent"}).json()["items"]
    assert [d["id"] for d in recent] == [loud["id"], quiet["id"]]


def test_no_voice_for_your_own_discussion(client, services, people):  # pylint: disable=unused-argument
    thread = _published(client, services)
    assert client.post(f"/discussions/{thread['id']}/voice", headers=_h("ana")).status_code == 400
    assert client.get(f"/discussions/{thread['id']}", headers=_h("ana")).json()["can"]["voice"] is False


def test_counts_per_entity(client, services, people):  # pylint: disable=unused-argument
    _published(client, services)
    _published(client, services, who="bea", entity_type="authority", entity_id="auth-lisboa")
    r = client.get("/discussions/counts", params={"entity_type": "company",
                                                  "ids": "gmr-acme,gmr-other"})
    assert r.json() == {"counts": {"gmr-acme": 1}}


# ── reports and removal ──────────────────────────────────────


def test_three_reports_hold_a_post(client, services, people):  # pylint: disable=unused-argument
    thread = _published(client, services)
    opening = thread["posts"][0]["id"]
    for who in ("bea", "caio"):
        r = client.post(f"/discussions/posts/{opening}/report",
                        json={"reason": "insult"}, headers=_h(who))
        assert r.status_code == 200
    # The same reader twice is one report.
    client.post(f"/discussions/posts/{opening}/report", json={"reason": "insult"}, headers=_h("caio"))
    assert client.get(f"/discussions/{thread['id']}").status_code == 200
    queue = client.get("/discussions/moderation/queue", headers=_h("mod")).json()["items"]
    assert queue[0]["post"]["review"]["open_reports"] == 2

    client.post(f"/discussions/posts/{opening}/report", json={"reason": "spam"}, headers=_h("dina"))
    assert client.get(f"/discussions/{thread['id']}").status_code == 404


def test_reports_are_checked(client, services, people):  # pylint: disable=unused-argument
    thread = _published(client, services)
    opening = thread["posts"][0]["id"]
    assert client.post(f"/discussions/posts/{opening}/report", json={"reason": "because"},
                       headers=_h("bea")).status_code == 400
    assert client.post(f"/discussions/posts/{opening}/report", json={"reason": "spam"},
                       headers=_h("ana")).status_code == 400


def test_an_author_or_a_moderator_removes_a_post(client, services, people):  # pylint: disable=unused-argument
    thread = _published(client, services)
    comment = _comment(client, thread["id"], "bea").json()
    _check(services, OK)
    assert client.delete(f"/discussions/posts/{comment['id']}", headers=_h("caio")).status_code == 403
    assert client.delete(f"/discussions/posts/{comment['id']}", headers=_h("bea")).json()["status"] == "removed"
    assert len(client.get(f"/discussions/{thread['id']}").json()["posts"]) == 1

    opening = thread["posts"][0]["id"]
    assert client.delete(f"/discussions/posts/{opening}", headers=_h("mod")).status_code == 200
    assert client.get(f"/discussions/{thread['id']}").status_code == 404
    assert services["discussion_repo"].log_lines[-1]["action"] == "discussion_post_removed"


def test_a_post_removed_while_checked_stays_removed(client, services, people):  # pylint: disable=unused-argument
    created = _start(client).json()
    opening = created["posts"][0]["id"]
    repo, svc = services["discussion_repo"], services["discussion_svc"]
    post, _thread = asyncio.run(repo.claim_next(timedelta(minutes=3)))
    client.delete(f"/discussions/posts/{opening}", headers=_h("ana"))
    asyncio.run(svc.apply_verdict(post, ModerationResult("ok")))
    assert asyncio.run(repo.get_post(opening)).status == "removed"


def test_repeat_blockers_are_listed_for_moderators(client, services, people):  # pylint: disable=unused-argument
    repo = services["discussion_repo"]
    for i in range(ds.REPEAT_BLOCKS):
        _start(client, title=f"Rant {i}")
        _check(services, BLOCK)
        # Let the cooldown pass so the next post is accepted.
        for post in repo._posts.values():  # pylint: disable=protected-access
            if post.blocked_at:
                post.blocked_at -= timedelta(days=1, hours=i)
    queue = client.get("/discussions/moderation/queue", headers=_h("mod")).json()
    assert queue["repeat_blockers"] == [{"user_id": _stable_uuid("ana"), "name": "ana",
                                         "blocks": ds.REPEAT_BLOCKS}]


def test_subject_names_the_entity_and_thread():
    assert subject_of("company", "ACME") == 'company "ACME"'
    assert subject_of("grant", "", "Why?") == 'grant, in the thread "Why?"'


# ── following ────────────────────────────────────────────────


def test_starting_or_commenting_follows_and_the_list_counts_whats_new(client, services, people):  # pylint: disable=unused-argument
    thread = _published(client, services)
    assert client.get(f"/discussions/{thread['id']}", headers=_h("ana")).json()["following"] is True
    _comment(client, thread["id"], "bea", "First.")
    _check(services, OK)
    assert client.get(f"/discussions/{thread['id']}", headers=_h("bea")).json()["following"] is True

    # Ana has not looked since Bea's comment.
    [item] = client.get("/discussions/following", headers=_h("ana")).json()["items"]
    assert item["id"] == thread["id"]
    assert item["new_posts"] == 1
    client.get(f"/discussions/{thread['id']}", headers=_h("ana"))
    assert client.get("/discussions/following", headers=_h("ana")).json()["items"][0]["new_posts"] == 0
    # Her own posts are not news to her.
    _comment(client, thread["id"], "ana", "Thanks.")
    _check(services, OK)
    assert client.get("/discussions/following", headers=_h("ana")).json()["items"][0]["new_posts"] == 0


def test_follow_is_a_toggle_for_any_reader(client, services, people):  # pylint: disable=unused-argument
    thread = _published(client, services)
    assert client.post(f"/discussions/{thread['id']}/follow", headers=_h("caio")).json() == {"following": True}
    assert len(client.get("/discussions/following", headers=_h("caio")).json()["items"]) == 1
    assert client.post(f"/discussions/{thread['id']}/follow", headers=_h("caio")).json() == {"following": False}
    assert client.get("/discussions/following", headers=_h("caio")).json()["items"] == []
    assert client.get(f"/discussions/{thread['id']}").json()["following"] is False
    assert client.post(f"/discussions/{thread['id']}/follow").status_code in (401, 403)


def test_the_hourly_cap_is_the_one_the_service_was_given(client, services, people):
    # The container gives it MAX_POSTS_PER_HOUR times the rate-limit
    # multiplier, which testing and staging set high: every gate run posts as
    # the same account.
    assert _start(client, title="Only one").status_code == 201
    service = ds.DiscussionService(services["discussion_repo"], services["report_repo"],
                                   services["authz_svc"], services["entity_directory"],
                                   max_posts_per_hour=1)
    ana = people["ana"].id
    assert asyncio.run(service.posting_status(ana))["reason"] == "hourly"
    assert asyncio.run(services["discussion_svc"].posting_status(ana))["can_post"] is True
