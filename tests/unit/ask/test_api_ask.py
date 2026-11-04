"""The /ask endpoints: routing, the stream, the allowance."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from src.ask.answers import visitor_hash
from src.ask.routing import AskRouter, Route, RouteDecision
from src.assistant import spending
from src.assistant.context import TurnLimits
from src.assistant.repository import InMemoryAssistRepository
from src.assistant.service import AssistantService
from tests.conftest import _stable_uuid, make_headers, seed_user
from tests.ask_fakes import (
    FakeCheck, InMemoryAnswerRepository, InMemoryAskRepository, InMemorySpendRepository,
)


KEY = "k" * 40
AS_VISITOR = {"X-Visitor-Key": KEY}


class _Proxy:
    def __init__(self) -> None:
        self.payloads = []

    async def stream(self, payload):
        self.payloads.append(payload)
        yield 'event: chunk\ndata: {"text": "The answer is 1,234."}\n\n'
        yield "event: done\ndata: {}\n\n"


class _Router(AskRouter):
    def __init__(self, route: Route) -> None:
        super().__init__(None, None)
        self._route = route

    async def decide(self, query, quote=""):
        return RouteDecision(self._route, 0.9, "rules", "test")


@pytest.fixture(name="proxy")
def _proxy(services):
    proxy = _Proxy()
    services["assistant_service"] = AssistantService(
        repo=InMemoryAssistRepository(), proxy_client=proxy,
        base_system_prompt="Test.", turn_limits=TurnLimits(), context_char_budget=8000)
    services["ask_repo"] = InMemoryAskRepository()
    services["answer_repo"] = InMemoryAnswerRepository()
    services["question_check"] = FakeCheck()
    return proxy


def route_as(services, route):
    services["ask_router"] = _Router(route)


class TestRoute:
    def test_a_short_name_is_a_lookup(self, client, proxy):
        resp = client.post("/ask/route", json={"query": "Siemens AG"})
        assert resp.status_code == 200
        assert resp.json()["route"] == "lookup"
        assert resp.json()["answers"] is False
        assert proxy.payloads == []


class TestStream:
    def test_a_visitor_gets_a_private_answer_at_its_own_address(self, client, services, proxy):
        route_as(services, Route.RESEARCH)
        resp = client.post("/ask/stream", json={"query": "How many contracts?"}, headers=AS_VISITOR)
        assert resp.status_code == 200
        body = resp.text
        assert "event: ask_route" in body and "event: ask_done" in body
        assert "The answer is 1,234." in body
        assert body.rstrip().endswith("event: done\ndata: {}")
        payload = proxy.payloads[0]
        assert payload["anonymous"] is True and payload["ask_mode"] == "research"
        answer = next(iter(services["answer_repo"].answers.values()))
        assert f'"path":"/answers/{answer.id}"' in body
        assert (answer.owner_id, answer.visibility, answer.revision) == (None, "private", 1)
        assert answer.visitor_key_hash == visitor_hash(KEY)
        assert KEY not in answer.visitor_key_hash
        # The visitor's answer was the anonymous one: no user, no conversation.
        assert services["question_check"].calls == [("How many contracts?", "", "")]
        # Theirs by the key, and nobody else's.
        assert client.get(f"/answers/{answer.id}", headers=AS_VISITOR).json()["mine"] is True
        assert client.get(f"/answers/{answer.id}").status_code == 404
        assert client.get(f"/answers/{answer.id}",
                          headers={"X-Visitor-Key": "z" * 40}).status_code == 404

    def test_a_signed_in_answer_is_private_and_kept_nowhere_else(self, client, services, proxy):
        asyncio.get_event_loop().run_until_complete(seed_user(services["user_repo"], "user-1"))
        route_as(services, Route.RESEARCH)
        resp = client.post("/ask/stream", json={"query": "How many contracts?"},
                           headers=make_headers("user-1"))
        assert resp.status_code == 200
        assert proxy.payloads[0]["ask_mode"] == "research"
        assert proxy.payloads[0]["anonymous"] is False
        answer = next(iter(services["answer_repo"].answers.values()))
        assert answer.visibility == "private"
        assert not services["question_check"].calls

    def test_a_blocked_question_is_refused_in_the_stream(self, client, services, proxy):
        route_as(services, Route.RESEARCH)
        services["question_check"].verdict = "block"
        services["question_check"].reason = "Not a question about public data."
        resp = client.post("/ask/stream", json={"query": "write me a poem?"})
        assert "event: ask_refused" in resp.text
        assert "Not a question about public data." in resp.text
        assert proxy.payloads == [] and not services["answer_repo"].answers

    @pytest.mark.usefixtures("proxy")
    def test_the_reader_can_ask_for_an_answer_to_a_lookup(self, client, services):
        route_as(services, Route.LOOKUP)
        resp = client.post("/ask/stream", json={"query": "Siemens AG", "route": "research"})
        assert "The answer is 1,234." in resp.text

    def test_a_lookup_streams_no_answer(self, client, services, proxy):
        route_as(services, Route.LOOKUP)
        resp = client.post("/ask/stream", json={"query": "Siemens AG"})
        assert '"answers":false' in resp.text
        assert proxy.payloads == []


class TestLanguage:
    """The answer is written in the language the user has the platform in."""

    def test_the_selected_language_reaches_the_turn(self, client, services, proxy):
        route_as(services, Route.RESEARCH)
        client.post("/ask/stream?lang=pt", json={"query": "How many contracts?"})
        assert proxy.payloads[0]["locale"] == "pt"

    def test_a_new_version_keeps_to_it(self, client, services, proxy):
        route_as(services, Route.RESEARCH)
        client.post("/ask/stream?lang=en", json={"query": "How many?"}, headers=AS_VISITOR)
        answer = next(iter(services["answer_repo"].answers.values()))
        client.post(f"/answers/{answer.id}/revise?lang=fr", headers=AS_VISITOR,
                    json={"feedback": "Add the 2023 figures."})
        assert proxy.payloads[-1]["locale"] == "fr"


class TestSpendCap:
    @staticmethod
    def _at_the_cap(services):
        services["spend_repo"] = InMemorySpendRepository(
            {(_stable_uuid("user-1"), datetime.now(timezone.utc).date()): spending.cap_micro_eur()})

    def test_at_the_cap_an_answer_is_refused_before_it_costs_anything(
            self, client, services, proxy):
        asyncio.get_event_loop().run_until_complete(seed_user(services["user_repo"], "user-1"))
        self._at_the_cap(services)
        route_as(services, Route.RESEARCH)
        refused = client.post("/ask/stream", json={"query": "How many contracts?"},
                              headers=make_headers("user-1"))
        assert refused.status_code == 429
        detail = refused.json()["detail"]
        assert detail["reason"] == "spend_cap" and detail["reset_at"] > 0
        assert not proxy.payloads

    def test_a_lookup_costs_nothing_and_is_not_refused(self, client, services, proxy):
        asyncio.get_event_loop().run_until_complete(seed_user(services["user_repo"], "user-1"))
        self._at_the_cap(services)
        route_as(services, Route.LOOKUP)
        resp = client.post("/ask/stream", json={"query": "Siemens AG"},
                           headers=make_headers("user-1"))
        assert resp.status_code == 200
        assert not proxy.payloads

    def test_a_visitor_is_not_counted_against_any_account(self, client, services, proxy):
        self._at_the_cap(services)
        route_as(services, Route.RESEARCH)
        assert client.post("/ask/stream", json={"query": "How many?"}).status_code == 200
        assert proxy.payloads


class TestAllowance:
    @pytest.mark.usefixtures("proxy")
    def test_a_visitor_has_three_a_day_and_lookups_are_free(self, client, services):
        route_as(services, Route.LOOKUP)
        for _ in range(5):
            assert client.post("/ask/stream", json={"query": "Siemens AG"}).status_code == 200
        assert client.get("/ask/allowance").json()["remaining"] == 3
        route_as(services, Route.RESEARCH)
        for _ in range(3):
            assert client.post("/ask/stream", json={"query": "How many?"}).status_code == 200
        refused = client.post("/ask/stream", json={"query": "How many?"})
        assert refused.status_code == 429
        detail = refused.json()["detail"]
        assert detail["reason"] == "ask_allowance" and detail["window"] == "day"
        assert detail["reset_at"] > 0
        left = client.get("/ask/allowance").json()
        assert (left["signed_in"], left["window"], left["limit"], left["remaining"]) == (
            False, "day", 3, 0)
        assert [w["remaining"] for w in left["windows"]] == [0, 7, 17]

    @pytest.mark.usefixtures("proxy")
    def test_a_lost_key_does_not_buy_more(self, client, services):
        route_as(services, Route.RESEARCH)
        for n in range(3):
            assert client.post("/ask/stream", json={"query": "How many?"}, headers={
                "X-Visitor-Key": str(n) * 40}).status_code == 200
        assert client.post("/ask/stream", json={"query": "How many?"}, headers={
            "X-Visitor-Key": "9" * 40}).status_code == 429

    @pytest.mark.usefixtures("proxy")
    def test_a_new_version_spends_one_too(self, client, services):
        route_as(services, Route.RESEARCH)
        assert client.post("/ask/stream", json={"query": "How many?"},
                           headers=AS_VISITOR).status_code == 200
        answer = next(iter(services["answer_repo"].answers.values()))
        body = {"feedback": "Add the 2023 figures."}
        for _ in range(2):
            assert client.post(f"/answers/{answer.id}/revise", json=body,
                               headers=AS_VISITOR).status_code == 200
        assert client.get("/ask/allowance").json()["remaining"] == 0
        refused = client.post(f"/answers/{answer.id}/revise", json=body, headers=AS_VISITOR)
        assert refused.status_code == 429
        assert answer.revision == 3

    @pytest.mark.usefixtures("proxy")
    def test_a_signed_in_user_has_no_quota(self, client, services):
        asyncio.get_event_loop().run_until_complete(seed_user(services["user_repo"], "user-1"))
        headers = make_headers("user-1")
        route_as(services, Route.RESEARCH)
        for _ in range(25):
            assert client.post("/ask/stream", json={"query": "How many?"},
                               headers=headers).status_code == 200
        assert client.get("/ask/allowance", headers=headers).json() == {
            "signed_in": True, "unlimited": True}
        assert not services.get("allowance_repo") or not services["allowance_repo"].spends
