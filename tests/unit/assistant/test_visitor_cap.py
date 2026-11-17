"""The visitors' daily cap: what all signed-out chat turns together may cost.

Signed-out turns ran on a free local model until 2026-11-17 and on DeepSeek
since, billed per turn with no account to count against. The per-address limit
(src/api/rate_limit.py) keeps one address from spending everything; this is the
number that bounds the bill (src/assistant/spending.py VisitorSpend).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from src.assistant import spending
from src.assistant.context import TurnLimits
from src.assistant.repository import InMemoryAssistRepository
from src.assistant.service import AssistantService, ChatRequest
from tests.ask_fakes import InMemorySpendRepository
from tests.conftest import make_headers, seed_user


class _RecordingProxy:
    """Keeps what it was asked; answers one chunk."""

    def __init__(self) -> None:
        self.payloads: list[dict] = []

    async def stream(self, payload):
        self.payloads.append(payload)
        yield "event: chunk\ndata: {\"text\": \"Hello\"}\n\n"


@pytest.fixture(name="proxy")
def _proxy(services):
    proxy = _RecordingProxy()
    services["assistant_service"] = AssistantService(
        repo=InMemoryAssistRepository(), proxy_client=proxy,
        base_system_prompt="t", turn_limits=TurnLimits(), context_char_budget=8000)
    return proxy


def _anon_post(client):
    return client.post("/assist/chat/stream", json={
        "message": "where do I find companies?", "conversation_key": "standalone:x",
        "context_block": ""})


class TestVisitorsDailyCap:
    """What all signed-out turns together may cost in a day (spending.VisitorSpend)."""

    @staticmethod
    def _spent(services, micro_eur):
        services["visitor_spend_repo"] = InMemorySpendRepository(
            {(spending.VISITORS, datetime.now(timezone.utc).date()): micro_eur})

    def test_a_signed_out_turn_is_refused_once_the_cap_is_spent(self, client, services, proxy):
        self._spent(services, spending.cap_micro_eur(
            spending.VISITOR_CAP_ENV, spending.DEFAULT_VISITOR_CAP_EUR))
        res = _anon_post(client)
        assert res.status_code == 429
        assert res.json()["detail"]["reason"] == "visitor_cap"
        assert not proxy.payloads, "the model must not be asked once the cap is spent"

    @pytest.mark.usefixtures("proxy")
    def test_under_the_cap_a_signed_out_turn_is_served(self, client, services):
        self._spent(services, 1)
        assert _anon_post(client).status_code == 200

    @pytest.mark.usefixtures("proxy")
    def test_a_signed_in_user_is_not_held_to_the_visitors_cap(self, client, services):
        self._spent(services, 10 * spending.cap_micro_eur(
            spending.VISITOR_CAP_ENV, spending.DEFAULT_VISITOR_CAP_EUR))
        asyncio.get_event_loop().run_until_complete(seed_user(services["user_repo"], "user-1"))
        res = client.post("/assist/chat/stream", headers=make_headers("user-1"),
                          json={"message": "hi", "conversation_key": "k", "context_block": ""})
        assert res.status_code == 200

    def test_what_a_signed_out_turn_cost_is_charged_to_the_visitors(self):
        class _Usage:
            async def stream(self, _payload):
                yield "event: chunk\ndata: {\"text\": \"Hi\"}\n\n"
                yield ("event: usage\ndata: {\"input_tokens\": 1000000, "
                       "\"output_tokens\": 0, \"cached_tokens\": 0}\n\n")

        repo = InMemorySpendRepository()
        service = AssistantService(
            repo=InMemoryAssistRepository(), proxy_client=_Usage(),
            base_system_prompt="t", turn_limits=TurnLimits(), context_char_budget=8000,
            spend=spending.Spending(visitors=spending.VisitorSpend(repo, cap=10**9)))
        req = ChatRequest(user_id=None, conversation_key="k", message="hi", context_block="")

        async def drain():
            return [line async for line in service.turn(req)]
        asyncio.get_event_loop().run_until_complete(drain())
        # 1M fresh input tokens on DeepSeek: $0.30, at 0.9 EUR per USD.
        assert repo.spent[(spending.VISITORS, datetime.now(timezone.utc).date())] == 270_000
