"""The /ask endpoints: routing, the stream, the allowance."""
from __future__ import annotations

import asyncio

import pytest

from src.api.rate_limit import limiter
from src.ask.routing import AskRouter, Route, RouteDecision
from src.assistant.context import TurnLimits
from src.assistant.repository import InMemoryAssistRepository
from src.assistant.service import AssistantService
from tests.conftest import make_headers, seed_user
from tests.ask_fakes import FakeCheck, InMemoryAnswerRepository, InMemoryAskRepository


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
    def test_a_visitor_gets_a_public_answer_of_their_own_address(self, client, services, proxy):
        route_as(services, Route.RESEARCH)
        resp = client.post("/ask/stream", json={"query": "How many contracts?"})
        assert resp.status_code == 200
        body = resp.text
        assert "event: ask_route" in body and "event: ask_done" in body
        assert "The answer is 1,234." in body
        assert body.rstrip().endswith("event: done\ndata: {}")
        payload = proxy.payloads[0]
        assert payload["anonymous"] is True and payload["ask_mode"] == "research"
        answer = next(iter(services["answer_repo"].answers.values()))
        assert f'"path":"/answers/{answer.id}"' in body
        assert (answer.owner_id, answer.visibility, answer.revision) == (None, "public", 1)
        # The visitor's answer was the anonymous one: no user, no conversation.
        assert services["question_check"].calls == [("How many contracts?", "", "")]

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


class TestAllowance:
    @pytest.fixture(autouse=True)
    def _enabled(self):
        limiter.enabled = True
        limiter.reset()
        yield
        limiter.reset()
        limiter.enabled = False

    @pytest.mark.usefixtures("proxy")
    def test_a_visitor_has_three_answers_a_day_and_lookups_are_free(self, client, services):
        route_as(services, Route.LOOKUP)
        for _ in range(5):
            assert client.post("/ask/stream", json={"query": "Siemens AG"}).status_code == 200
        assert client.get("/ask/allowance").json()["remaining"] == 3
        route_as(services, Route.RESEARCH)
        for _ in range(3):
            assert client.post("/ask/stream", json={"query": "How many?"}).status_code == 200
        refused = client.post("/ask/stream", json={"query": "How many?"})
        assert refused.status_code == 429
        assert refused.json()["detail"]["reason"] == "ask_allowance"
        assert client.get("/ask/allowance").json() | {"reset_at": None} == {
            "signed_in": False, "limit": 3, "remaining": 0, "reset_at": None}
