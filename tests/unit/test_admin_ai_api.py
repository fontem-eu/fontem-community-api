"""The admin AI activity endpoints: who may read the record, and what it says.

The record is everything anyone asked the assistant and everything it said, so
the first half of this file is refusal — anonymous callers, every trust level
short of admin, a moderator, an admin whose email is not confirmed — each
refusal written to the authorisation audit log. The second half is the record
as an administrator reads it.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from tests.conftest import make_headers, seed_user

ADMIN = "ai-audit-admin"
ACTION = "admin:ai_audit"
NOW = datetime.now(timezone.utc)
ENDPOINTS = ("/admin/ai/summary", "/admin/ai/interactions")


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _audit_rows(services):
    return [row for row in services["authz_audit_repo"].rows if row.action == ACTION]


@pytest.fixture()
def admin(services):
    return _run(seed_user(services["user_repo"], ADMIN, trust_level="admin"))


@pytest.fixture()
def asker(services):
    return _run(seed_user(services["user_repo"], "ai-audit-asker"))


def _seed(services, **row):
    _run(services["ai_audit"].add({"surface": "chat", "asker": "visitor", **row}))
    return services["ai_audit"].rows[-1]


def _get(client, path, who=ADMIN, **params):
    return client.get(path, params=params, headers=make_headers(who))


# ── Who may read it ──────────────────────────────────────────────────────

@pytest.mark.parametrize("path", ENDPOINTS)
def test_it_requires_authentication(client, services, path):
    assert client.get(path).status_code in (401, 403)
    assert _audit_rows(services) == []


@pytest.mark.parametrize("level", ["new_user", "commenter", "contributor", "moderator"])
def test_every_trust_level_short_of_admin_is_refused_and_audited(client, services, level):
    label = f"ai-audit-{level}"
    user = _run(seed_user(services["user_repo"], label, trust_level=level))
    for path in ENDPOINTS:
        assert _get(client, path, who=label).status_code == 403
    assert [(r.user_id, r.allowed) for r in _audit_rows(services)] == [(user.id, False)] * 2


def test_a_moderator_role_is_not_enough(client, services):
    _run(seed_user(services["user_repo"], "ai-audit-mod-role", roles=["moderator"]))
    assert _get(client, "/admin/ai/summary", who="ai-audit-mod-role").status_code == 403


def test_an_admin_whose_email_is_not_confirmed_is_refused(client, services):
    _run(seed_user(services["user_repo"], "ai-audit-unverified", trust_level="admin",
                   email_verified=False))
    assert _get(client, "/admin/ai/summary", who="ai-audit-unverified").status_code == 403


def test_an_admins_reading_is_audited(client, services, admin):
    _seed(services, question="q")
    assert _get(client, "/admin/ai/interactions").status_code == 200
    assert [(r.user_id, r.allowed) for r in _audit_rows(services)] == [(admin.id, True)]


# ── What it says ─────────────────────────────────────────────────────────

@pytest.mark.usefixtures("admin")
def test_the_list_is_newest_first_with_who_asked(client, services, asker):
    _seed(services, question="older", created_at=NOW - timedelta(hours=2))
    _seed(services, surface="ask", asker="user", user_id=asker.id, question="newer",
          reply="Yes.", model="deepseek-v4.1-flash", details={"route": "fact_check"},
          tools=[{"tool": "t"}], status="ok", answer_id="answer-1", cost_micro_eur=120,
          created_at=NOW - timedelta(hours=1))
    body = _get(client, "/admin/ai/interactions").json()
    assert [r["question"] for r in body["interactions"]] == ["newer", "older"]
    newer = body["interactions"][0]
    assert newer["user"] == {"id": asker.id, "email": asker.email, "name": asker.name}
    assert (newer["route"], newer["tools"], newer["answer_id"], newer["cost_micro_eur"]) == (
        "fact_check", 1, "answer-1", 120)
    assert body["interactions"][1]["user"] is None and body["next"] is None


@pytest.mark.usefixtures("admin")
def test_a_long_question_is_cut_in_the_list_and_whole_in_the_detail(client, services):
    row = _seed(services, question="why " * 200, reply="because " * 200,
                tools=[{"tool": "search_entities", "args": "{}"}], error="",
                tokens_in=5, tokens_out=7)
    listed = _get(client, "/admin/ai/interactions").json()["interactions"][0]
    assert len(listed["question"]) < 300 and listed["question"].endswith("…")
    detail = _get(client, f"/admin/ai/interactions/{row['id']}").json()
    assert detail["question"] == "why " * 200 and detail["reply"] == "because " * 200
    assert detail["tools"] == [{"tool": "search_entities", "args": "{}"}]
    assert (detail["tokens_in"], detail["tokens_out"]) == (5, 7)


@pytest.mark.usefixtures("admin")
@pytest.mark.parametrize("params, expected", [
    ({"surface": "ask"}, ["b"]),
    ({"asker": "user"}, ["c"]),
    ({"status": "error"}, ["c"]),
    ({"q": "TENDER"}, ["b"]),
])
def test_each_filter_narrows(client, services, asker, params, expected):
    _seed(services, question="a")
    _seed(services, surface="ask", question="b", reply="about a tender")
    _seed(services, asker="user", user_id=asker.id, question="c", status="error")
    got = _get(client, "/admin/ai/interactions", **params).json()["interactions"]
    assert [r["question"] for r in got] == expected


@pytest.mark.usefixtures("admin")
def test_pages_follow_one_another_without_gaps_or_repeats(client, services):
    for i in range(5):
        _seed(services, question=f"q{i}", created_at=NOW - timedelta(minutes=i))
    first = _get(client, "/admin/ai/interactions", limit=2).json()
    second = _get(client, "/admin/ai/interactions", limit=2, before=first["next"]).json()
    third = _get(client, "/admin/ai/interactions", limit=2, before=second["next"]).json()
    seen = [r["question"] for page in (first, second, third) for r in page["interactions"]]
    assert seen == ["q0", "q1", "q2", "q3", "q4"] and third["next"] is None


@pytest.mark.usefixtures("admin")
@pytest.mark.parametrize("params", [{"surface": "email"}, {"asker": "bot"}, {"status": "great"},
                                    {"before": "not-a-cursor"}, {"user_id": "someone"},
                                    {"q": "x" * 201}])
def test_a_filter_it_does_not_know_is_refused(client, params):
    assert _get(client, "/admin/ai/interactions", **params).status_code == 400


@pytest.mark.usefixtures("admin")
@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 201}])
def test_out_of_bounds_pages_are_rejected(client, params):
    assert _get(client, "/admin/ai/interactions", **params).status_code == 422


@pytest.mark.usefixtures("admin")
@pytest.mark.parametrize("ident", ["7c9e6679-7425-40de-944b-e07fc1f90ae7", "not-a-uuid"])
def test_an_interaction_that_is_not_there_is_404(client, ident):
    assert _get(client, f"/admin/ai/interactions/{ident}").status_code == 404


@pytest.mark.usefixtures("admin")
def test_the_summary_counts_costs_and_times_each_day(client, services, asker):
    _seed(services, question="a", duration_ms=1000, model="m1", status="ok")
    _seed(services, surface="ask", question="b", duration_ms=3000, model="m1", status="ok",
          cost_micro_eur=50)
    _seed(services, asker="user", user_id=asker.id, question="c", duration_ms=9000,
          model="m2", status="error", cost_micro_eur=25)
    _seed(services, surface="ask", question="d", status="routed")
    _seed(services, question="too old", created_at=NOW - timedelta(days=40))
    body = _get(client, "/admin/ai/summary", days=7).json()
    totals = body["totals"]
    assert (totals["interactions"], totals["visitors"], totals["signed_in"], totals["users"]) == (
        4, 3, 1, 1)
    assert totals["by_surface"] == {"chat": 2, "ask": 2}
    assert totals["by_status"] == {"ok": 2, "error": 1, "routed": 1}
    assert (totals["cost_micro_eur"], totals["p50_ms"], totals["p95_ms"]) == (75, 3000, 8400)
    assert len(body["by_day"]) == 7 and body["days"] == 7
    today = body["by_day"][-1]
    assert (today["interactions"], today["chat"], today["ask"], today["errors"]) == (4, 2, 2, 1)
    assert sum(d["interactions"] for d in body["by_day"][:-1]) == 0
    assert [(m["model"], m["interactions"]) for m in body["by_model"]] == [("m1", 2), ("m2", 1)]


@pytest.mark.usefixtures("admin")
@pytest.mark.parametrize("days", [0, 366])
def test_a_summary_window_out_of_bounds_is_rejected(client, days):
    assert _get(client, "/admin/ai/summary", days=days).status_code == 422
