"""Briefing items in the reader's language (title_translations).

An item keeps the title it was stored with; the translation is looked up
when the item is shown, and the original stays beside it.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name,unused-argument
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from src.domain.feed import FeedItem
from src.services.title_translations import (
    MAX_KEYS, HttpTitleTranslator, clean_lang, localise,
)
# The fixture, reused; pytest finds it by name.
from tests.unit.test_briefings_api import briefing  # pylint: disable=unused-import


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class FakeTranslator:
    def __init__(self, contracts=None, cohesion=None, buyers=None, lobbyists=None):
        self.found = {"contracts": contracts or {}, "cohesion": cohesion or {},
                      "buyers": buyers or {}, "lobbyists": lobbyists or {}}
        self.calls = []

    async def lookup(self, lang, **asked):
        self.calls.append((lang, *(list(asked.get(b) or ()) for b in
                                   ("contracts", "cohesion", "buyers", "lobbyists"))))
        return self.found


def _contract(key="k1", title="Léčivý přípravek"):
    return FeedItem(item_id=key, title="Nemocnice awarded 1 EUR to X", summary=title,
                    facets={"kind": "contract", "headline": title})


def _grant(qid="Q1", title="Upgrading of the port"):
    return FeedItem(item_id=f"cohesion:{qid}", title=f"{title} — 5 EUR from ERDF",
                    summary="Transport ERDF", facets={"kind": "cohesion", "headline": title})


def test_clean_lang():
    assert [clean_lang(x) for x in ("de", "DE-at", "pt_BR", "xx", "", None)] == [
        "de", "de", "pt", None, None, None]


def test_a_contract_headline_and_summary_are_translated_and_the_original_kept():
    item = _contract()
    [out] = _run(localise([item], "en", FakeTranslator(contracts={"k1": "Medicinal product"})))
    assert out.facets["headline"] == "Medicinal product"
    assert out.facets["headline_original"] == "Léčivý přípravek"
    assert out.summary == "Medicinal product"
    # The Atom sentence is left alone, and the stored item is not changed.
    assert out.title == item.title
    assert item.facets["headline"] == "Léčivý přípravek"


def test_a_grant_headline_is_translated_but_its_programme_stays():
    [out] = _run(localise([_grant()], "de", FakeTranslator(cohesion={"Q1": "Ausbau des Hafens"})))
    assert out.facets["headline"] == "Ausbau des Hafens"
    assert out.facets["headline_original"] == "Upgrading of the port"
    assert out.summary == "Transport ERDF"


def test_untranslated_and_other_items_are_shown_as_stored():
    lobby = FeedItem(item_id="lobby:1", title="X updated its declaration",
                     facets={"kind": "lobbying", "headline": "X"})
    items = [_contract("k2"), lobby]
    fake = FakeTranslator()
    assert _run(localise(items, "en", fake)) == items
    # Only contracts and grants are looked up (and no buyer: _contract names none).
    assert fake.calls == [("en", ["k2"], [], [], [])]


def test_no_language_or_no_translator_means_no_lookup():
    fake = FakeTranslator(contracts={"k1": "x"})
    items = [_contract()]
    assert _run(localise(items, None, fake)) == items
    assert _run(localise(items, "en", None)) == items
    assert not fake.calls


# ── a contract card's buyer ───────────────────────────────────────────

def _with_buyer(key="k1", buyer="Ředitelství silnic a dálnic s. p."):
    item = _contract(key)
    item.facets = {**item.facets, "from": buyer, "from_more": 0}
    return item


def test_a_contract_cards_buyer_is_named_in_the_readers_language():
    item = _with_buyer()
    fake = FakeTranslator(buyers={"k1": ("Straßen- und Autobahndirektion",
                                         "Ředitelství silnic a dálnic s. p.")})
    [out] = _run(localise([item], "de", fake))
    assert out.facets["from"] == "Straßen- und Autobahndirektion"
    assert out.facets["from_original"] == "Ředitelství silnic a dálnic s. p."
    # Looked up by the card's contract key; the stored item is not changed.
    assert fake.calls == [("de", ["k1"], [], ["k1"], [])]
    assert item.facets["from"] == "Ředitelství silnic a dálnic s. p."


def test_a_buyer_is_left_alone_unless_it_is_the_one_the_card_names():
    # The graph moved since the card was stored: its first buyer is now
    # another authority. Translating that one would name the wrong buyer.
    item = _with_buyer(buyer="Město Klatovy")
    fake = FakeTranslator(buyers={"k1": ("Straßen- und Autobahndirektion",
                                         "Ředitelství silnic a dálnic s. p.")})
    [out] = _run(localise([item], "de", fake))
    assert out.facets["from"] == "Město Klatovy"
    assert "from_original" not in out.facets


def test_the_headline_and_the_buyer_are_both_translated():
    fake = FakeTranslator(contracts={"k1": "Medicinal product"},
                          buyers={"k1": ("Roads Directorate", "Ředitelství silnic a dálnic s. p.")})
    [out] = _run(localise([_with_buyer()], "en", fake))
    assert (out.facets["headline"], out.facets["from"]) == ("Medicinal product",
                                                            "Roads Directorate")


# ── the HTTP client ───────────────────────────────────────────────────

def _transport(seen, body=None, status=200):
    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(status, json=body if body is not None else {
            "contracts": {"k1": {"title": "Medicinal product", "original": "Léčivý"}},
            "cohesion": {}})
    return httpx.MockTransport(handler)


def test_the_client_asks_fontem_api_once_and_remembers_hits_and_misses():
    seen = []
    client = HttpTitleTranslator(base_url="http://api", transport=_transport(seen))
    first = _run(client.lookup("en", contracts=["k1", "k2", "k1"]))
    again = _run(client.lookup("en", contracts=["k1", "k2"]))
    assert first == again == {"contracts": {"k1": "Medicinal product"}, "cohesion": {},
                              "buyers": {}, "lobbyists": {},
                   "debates": {}}
    assert seen == [{"lang": "en", "contract_keys": ["k1", "k2"], "cohesion_ids": [],
                     "buyer_contract_keys": [], "lobbyist_ids": [], "debate_ids": []}]
    # Another language is another question.
    _run(client.lookup("de", contracts=["k1"]))
    assert len(seen) == 2


def test_the_client_splits_a_long_page_into_requests_fontem_api_accepts():
    seen = []
    client = HttpTitleTranslator(base_url="http://api", transport=_transport(seen, body={}))
    _run(client.lookup("en", contracts=[f"k{i}" for i in range(MAX_KEYS + 3)],
                       cohesion=["Q1"]))
    assert [len(s["contract_keys"]) for s in seen] == [MAX_KEYS, 3]
    assert [s["cohesion_ids"] for s in seen] == [["Q1"], []]


def test_an_unreachable_api_costs_the_translations_not_the_page():
    seen = []
    client = HttpTitleTranslator(base_url="http://api", transport=_transport(seen, status=503))
    assert _run(client.lookup("en", contracts=["k1"])) == {"contracts": {}, "cohesion": {},
                                                     "buyers": {}, "lobbyists": {},
                   "debates": {}}
    # A failure is not remembered: the next page asks again.
    _run(client.lookup("en", contracts=["k1"]))
    assert len(seen) == 2


def test_the_client_asks_for_buyers_and_keeps_the_stored_name_beside_each():
    seen = []
    client = HttpTitleTranslator(base_url="http://api", transport=_transport(seen, body={
        "buyers": {"k1": {"title": "Straßen- und Autobahndirektion",
                          "original": "Ředitelství silnic a dálnic s. p."}}}))
    first = _run(client.lookup("de", buyers=["k1", "k2"]))
    again = _run(client.lookup("de", buyers=["k1", "k2"]))
    assert first["buyers"] == again["buyers"] == {
        "k1": ("Straßen- und Autobahndirektion", "Ředitelství silnic a dálnic s. p.")}
    assert [s["buyer_contract_keys"] for s in seen] == [["k1", "k2"]]


# ── what a lobby works for, on its card ──────────────────────────────

BRAUER = "Vertritt die deutsche Brauwirtschaft bei der EU."


def _lobby(did="71234567890-12"):
    return FeedItem(item_id=f"lobby:{did}:2026-10-09",
                    title="Deutscher Brauer-Bund updated its EU lobbying declaration",
                    summary="Trade and business associations",
                    facets={"kind": "lobby", "headline": "Deutscher Brauer-Bund",
                            "from": "Deutscher Brauer-Bund", "to": []})


def test_a_lobby_card_says_what_the_lobby_works_for_in_the_readers_language():
    fake = FakeTranslator(lobbyists={"71234567890-12": (
        "Représente la brasserie allemande auprès de l'UE.", "fr")})
    [out] = _run(localise([_lobby()], "fr", fake))
    assert out.facets["machine_summary"] == "Représente la brasserie allemande auprès de l'UE."
    assert out.facets["machine_summary_lang"] == "fr"
    assert fake.calls[-1][4] == ["71234567890-12"]
    # The card's name, category and sentence are as stored.
    assert out.facets["headline"] == "Deutscher Brauer-Bund"
    assert out.summary == "Trade and business associations"


def test_a_lobby_card_without_a_summary_is_shown_as_stored():
    item = _lobby()
    [out] = _run(localise([item], "fr", FakeTranslator()))
    assert out is item and "machine_summary" not in out.facets


def test_only_lobby_cards_are_asked_about():
    fake = FakeTranslator()
    _run(localise([_contract(), _grant(), _lobby("1-2")], "de", fake))
    assert fake.calls[-1][4] == ["1-2"]


def test_the_client_asks_for_lobbyists_and_remembers_what_they_work_for():
    seen = []
    client = HttpTitleTranslator(base_url="http://api", transport=_transport(seen, body={
        "lobbyists": {"L1": {"summary": BRAUER, "summary_lang": "de"}}}))
    first = _run(client.lookup("pl", lobbyists=["L1", "L2"]))
    again = _run(client.lookup("pl", lobbyists=["L1", "L2"]))
    assert first["lobbyists"] == again["lobbyists"] == {"L1": (BRAUER, "de")}
    assert [s["lobbyist_ids"] for s in seen] == [["L1", "L2"]]


# ── the briefing endpoint ─────────────────────────────────────────────

@pytest.fixture()
def translating(services):
    svc = services["briefing_svc"]
    fake = FakeTranslator()
    svc._translator = fake  # pylint: disable=protected-access
    yield fake
    svc._translator = None  # pylint: disable=protected-access


def test_the_briefing_endpoint_translates_for_the_readers_language(client, services, briefing,
                                                                  translating):
    _, query = briefing
    now = datetime.now(timezone.utc)
    _run(services["feed_repo"].upsert_items([FeedItem(
        query_id=query.id, item_id="cz-1", item_time=now - timedelta(hours=1), nuts=["PT17"],
        rank_value=20_000_000, title="Nemocnice awarded", link="https://fontem.eu/contract/9",
        summary="Léčivý přípravek",
        facets={"kind": "contract", "headline": "Léčivý přípravek"})]))
    translating.found["contracts"] = {"cz-1": "Medicinal product"}
    body = client.get("/briefings/public-investment?nuts=PT&lang=en").json()
    item = next(i for i in body["items"] if i["item_id"] == "cz-1")
    assert item["facets"]["headline"] == "Medicinal product"
    assert item["facets"]["headline_original"] == "Léčivý přípravek"
    assert translating.calls[-1][0] == "en"
    # Without a language (or with one outside the 24) the stored text is shown.
    plain = client.get("/briefings/public-investment?nuts=PT&lang=xx").json()
    item = next(i for i in plain["items"] if i["item_id"] == "cz-1")
    assert item["facets"]["headline"] == "Léčivý přípravek"


def test_the_briefing_endpoint_puts_what_a_lobby_works_for_on_its_card(
        client, services, briefing, translating):
    _, query = briefing
    now = datetime.now(timezone.utc)
    _run(services["feed_repo"].upsert_items([FeedItem(
        query_id=query.id, item_id="lobby:71234567890-12:2026-10-09",
        item_time=now - timedelta(hours=1), nuts=["EU"], rank_value=50_000,
        title="Deutscher Brauer-Bund updated its EU lobbying declaration",
        link="https://fontem.eu/lobbyist/71234567890-12", summary="Trade and business associations",
        facets={"kind": "lobby", "headline": "Deutscher Brauer-Bund", "from": "Deutscher Brauer-Bund",
                "to": []})]))
    translating.found["lobbyists"] = {"71234567890-12": (BRAUER, "de")}
    body = client.get("/briefings/public-investment?nuts=EU&lang=de").json()
    item = next(i for i in body["items"] if i["item_id"].startswith("lobby:"))
    assert item["facets"]["machine_summary"] == BRAUER
    assert item["facets"]["machine_summary_lang"] == "de"
