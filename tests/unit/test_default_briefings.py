"""The briefing everyone starts with: the European Parliament's debates."""
# pylint: disable=missing-function-docstring,redefined-outer-name,unused-argument
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from importlib import import_module

import pytest

from src.domain.feed import FeedItem, Watch
from src.domain.named_query import NamedQuery, QueryGroup
from src.infra.memory.mem_feed_repo import InMemoryFeedRepository
from src.infra.memory.mem_named_query_repo import InMemoryNamedQueryRepository
from src.services import feed_contract
from src.services.briefing_service import BriefingService, feed_weeks
from src.services.feed_runner import FeedRunner
from src.services.query_executor import ExecResult
from src.services.title_translations import localise
from tests.conftest import make_headers, seed_user
from tests.fake_query_executor import CONTRACT_COLUMNS, FakeQueryExecutor
# The fixture, reused; pytest finds it by name.
from tests.unit.test_briefings_api import MEMBER, briefing  # pylint: disable=unused-import

MIGRATION = import_module("migrations.versions.046_parliament_briefing")
DEBATE = "MTG-PL-2026-11-25-PVCRE-ITM-14"


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


@pytest.fixture()
def debates(services):
    """The parliament briefing with one debate in it, followed by default."""
    cat, feed = services["named_query_repo"], services["feed_repo"]
    query = _run(cat.create_query(NamedQuery(
        slug="parliament-debates", name="European Parliament debates", lang="cypher",
        status="published", contract_ok=True, lag_days=35)))
    group = _run(cat.create_group(QueryGroup(
        slug="eu-parliament", name="European Parliament debates", visibility="public",
        default_volume=5)))
    _run(cat.set_group_queries(group.id, [query.id]))
    feed.membership[query.id] = [group.id]
    feed.published.add(query.id)
    _run(feed.upsert_items([FeedItem(
        query_id=query.id, item_id=DEBATE, item_time=datetime.now(timezone.utc) - timedelta(days=40),
        nuts=["PT", "FR"], rank_value=59, title="59 people spoke …",
        link=f"https://dargle.eu/debates/{DEBATE}", summary="Hate speech",
        facets={"kind": "debate", "headline": "Hate speech", "speakers": 59})]))
    return group


# ── the saved query ───────────────────────────────────────────────────


def test_the_seeded_query_meets_the_feed_contract():
    """It is published by a migration, not through the validator, so this is
    where the validator looks at it."""
    query = NamedQuery(slug="parliament-debates", lang="cypher", query=MIGRATION.DEBATES_QUERY)
    failed = [c.reason for c in feed_contract.static_checks(query) if not c.passed]
    assert not failed
    for column in (*feed_contract.REQUIRED_COLUMNS, "summary", "facets"):
        assert f" AS {column}" in MIGRATION.DEBATES_QUERY
    assert MIGRATION.down_revision == "045"


def test_the_seeded_query_names_every_member_state():
    """A country missing here is one whose readers see no debate."""
    from src.services.feed_runner import EU_COUNTRIES  # pylint: disable=import-outside-toplevel
    assert all(f"THEN '{code}'" in MIGRATION.DEBATES_QUERY for code in EU_COUNTRIES)


# ── a window as long as the source is late ────────────────────────────


def test_a_late_source_is_re_read_as_far_back_as_it_is_late():
    catalogue, feed, executor = (
        InMemoryNamedQueryRepository(), InMemoryFeedRepository(), FakeQueryExecutor())
    late = _run(catalogue.create_query(NamedQuery(
        slug="parliament-debates", lang="cypher", status="published", lag_days=35,
        query="MATCH (d) WHERE d.n IN $nuts AND d.t > $since RETURN d")))
    executor.default = ExecResult(columns=CONTRACT_COLUMNS, rows=[
        [DEBATE, "2026-11-25T16:40:02+01:00", ["PT"], 59, "t", "https://x/1"]], row_count=1)
    runner = FeedRunner(queries=catalogue, feed=feed, executor=executor)
    run = _run(runner.run_query(late, now=datetime(2026, 12, 14, tzinfo=timezone.utc)))
    assert (run.partitions, run.items_new) == (36, 1)
    assert min(call["params"]["since"] for call in executor.calls).startswith("2026-11-08")


def test_a_late_source_still_gets_its_four_weeks_on_the_feed(client, debates):
    """Forty days old, and found a week ago: on the feed."""
    assert feed_weeks(QueryGroup(queries=[NamedQuery()])) == 4
    assert feed_weeks(QueryGroup(queries=[NamedQuery(), NamedQuery(lag_days=35)])) == 9
    items = client.get("/briefings/eu-parliament").json()["items"]
    assert [i["item_id"] for i in items] == [DEBATE]


def test_a_region_is_the_debates_its_members_spoke_in(client, debates):
    def shown(nuts):
        return client.get("/briefings/eu-parliament", params={"nuts": nuts}).json()["items"]
    assert len(shown("PT")) == 1 and not shown("DE")


# ── everyone starts with it ───────────────────────────────────────────


def _register(client, email="new@example.eu"):
    r = client.post("/auth/register", json={
        "email": email, "password": "long-enough-1", "name": "New Reader"})
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_a_new_account_follows_the_default_briefings_and_no_other(client, briefing, debates):
    watch, = client.get("/me/watches", headers=_register(client)).json()
    assert watch["group_id"] == debates.id
    assert (watch["nuts"], watch["volume_per_week"], watch["origin"]) == (["EU"], 5, "default")


def test_removing_it_is_final(client, debates):
    headers = _register(client)
    watch, = client.get("/me/watches", headers=headers).json()
    assert client.delete(f"/me/watches/{watch['id']}", headers=headers).status_code == 204
    login = client.post("/auth/login", json={
        "email": "new@example.eu", "password": "long-enough-1"}).json()
    again = {"Authorization": f"Bearer {login['access_token']}"}
    assert client.get("/me/watches", headers=again).json() == []


def test_changing_or_asking_for_it_makes_it_the_readers_own(client, debates):
    headers = _register(client)
    watch, = client.get("/me/watches", headers=headers).json()
    changed = client.patch(f"/me/watches/{watch['id']}", headers=headers,
                           json={"volume_per_week": 10}).json()
    assert changed["origin"] == "reader"
    headers = _register(client, "second@example.eu")
    given, = client.get("/me/watches", headers=headers).json()
    asked = client.post("/briefings/eu-parliament/watches", headers=headers,
                        json={"nuts": ["EU"], "volume_per_week": 5}).json()
    assert (asked["id"], asked["origin"]) == (given["id"], "reader")


def test_the_catalogue_says_what_a_visitor_is_shown(client, briefing, debates):
    volumes = {b["slug"]: b["default_volume"] for b in client.get("/briefings").json()}
    assert volumes == {"public-investment": None, "eu-parliament": 5}


def test_an_existing_account_is_left_as_it_is(client, services, debates):
    _run(seed_user(services["user_repo"], MEMBER, trust_level="contributor"))
    assert client.get("/me/watches", headers=make_headers(MEMBER)).json() == []


def test_signing_up_does_not_depend_on_it():
    class _Down(InMemoryFeedRepository):
        async def create_watch(self, watch: Watch) -> Watch:
            raise ConnectionError("no database")

    catalogue = InMemoryNamedQueryRepository()
    query = _run(catalogue.create_query(NamedQuery(slug="q", status="published")))
    group = _run(catalogue.create_group(QueryGroup(slug="g", default_volume=5)))
    _run(catalogue.set_group_queries(group.id, [query.id]))
    _run(BriefingService(catalogue=catalogue, feed=_Down()).give_defaults("u-1"))


# ── in the reader's language ──────────────────────────────────────────


def test_a_debate_is_titled_by_the_parliament_in_the_readers_language():
    class _Titles:
        async def lookup(self, lang, **asked):
            assert (lang, asked["debates"]) == ("pt", [DEBATE])
            return {"debates": {DEBATE: "Discurso de ódio"}}

    item = FeedItem(item_id=DEBATE, summary="Hate speech",
                    facets={"kind": "debate", "headline": "Hate speech", "speakers": 59})
    shown, = _run(localise([item], "pt", _Titles()))
    assert (shown.facets["headline"], shown.summary) == ("Discurso de ódio", "Discurso de ódio")
    assert "headline_original" not in shown.facets   # official, not a machine's
    assert item.facets["headline"] == "Hate speech"
