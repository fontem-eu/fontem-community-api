"""A turn keeps its work as it goes, and pays for each step as it goes.

A turn now runs on its own (src/assistant/turns.py) and can end part-way:
stopped, past its time limit, or with its pod. Before, everything was
committed and charged at the very end, so a turn cut short kept nothing, not
even the question, and cost the user nothing although the provider had billed
every model request it made.
"""
# pylint: disable=missing-function-docstring,too-few-public-methods
from __future__ import annotations

import asyncio
import contextlib
import json
from types import SimpleNamespace

from src.assistant.context import TurnLimits
from src.assistant.pydantic_ai_client import PydanticAIProxyClient
from src.assistant.repository import InMemoryAssistRepository
from src.assistant.service import AssistantService, ChatRequest, _Meter
from src.assistant.spending import Spending
from src.assistant.tokens import TokenUsage
from src.assistant.tool_runtime import _sse


class _CountingRepo(InMemoryAssistRepository):
    def __init__(self) -> None:
        super().__init__()
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1


class _Proxy:
    """Streams `blocks`, then waits forever if `hang`."""

    def __init__(self, blocks: list[str], hang: bool = False) -> None:
        self.blocks = blocks
        self.hang = hang
        self.sent = 0

    async def stream(self, _payload):
        for block in self.blocks:
            self.sent += 1
            yield block
        if self.hang:
            await asyncio.Event().wait()


class _Charges:
    def __init__(self) -> None:
        self.charged: list[TokenUsage] = []

    async def charge(self, _user, _credential, _model, usage: TokenUsage) -> None:
        self.charged.append(usage)


def _service(proxy, repo=None, charges=None) -> AssistantService:
    return AssistantService(
        repo=repo or _CountingRepo(), proxy_client=proxy,
        base_system_prompt="Test assistant.", turn_limits=TurnLimits(),
        context_char_budget=8000, spend=Spending(people=charges) if charges else None)


def _req() -> ChatRequest:
    return ChatRequest(user_id="user-1", conversation_key="chat:a",
                       message="How many contracts?", context_block="")


def _usage(inp: int, out: int) -> str:
    return _sse("usage", {"input_tokens": inp, "output_tokens": out})


def _tool_result() -> str:
    return _sse("tool_result", {"tool": "mcp__gmr__search_entities", "args": {"query": "x"},
                                "result": "[]", "id": "call-1"})


async def _drain(service, req) -> list[str]:
    return [line async for line in service.turn(req)]


async def _cut_after(service, proxy: _Proxy, sent: int) -> None:
    """Run a turn, and cancel it once the proxy has sent `sent` blocks."""
    task = asyncio.create_task(_drain(service, _req()))
    async with asyncio.timeout(3):
        while proxy.sent < sent:
            await asyncio.sleep(0.005)
    await asyncio.sleep(0.01)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


class TestKeptAsItGoes:

    async def test_the_question_is_committed_before_the_model_answers(self):
        repo = _CountingRepo()
        proxy = _Proxy([], hang=True)
        service = _service(proxy, repo)
        task = asyncio.create_task(_drain(service, _req()))
        async with asyncio.timeout(3):
            while not repo.commits:
                await asyncio.sleep(0.005)
        conv = await repo.find_or_create_conversation("user-1", "chat:a")
        assert [m.role for m in await repo.list_messages(conv.id)] == ["user"]
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def test_each_tool_step_is_committed_when_it_lands(self):
        repo = _CountingRepo()
        proxy = _Proxy([_tool_result()], hang=True)
        await _cut_after(_service(proxy, repo), proxy, 1)
        conv = await repo.find_or_create_conversation("user-1", "chat:a")
        assert [m.role for m in await repo.list_messages(conv.id)] == ["user", "tool"]
        assert repo.commits >= 2

    async def test_a_turn_cut_short_keeps_what_the_user_already_read(self):
        repo = _CountingRepo()
        proxy = _Proxy([_sse("chunk", {"text": "Half an ans"})], hang=True)
        await _cut_after(_service(proxy, repo), proxy, 1)
        conv = await repo.find_or_create_conversation("user-1", "chat:a")
        rows = await repo.list_messages(conv.id)
        assert [m.role for m in rows] == ["user", "assistant"]
        assert rows[1].content == "Half an ans"
        assert rows[1].extras == {"cut_short": True}


class TestPaidAsItGoes:

    async def test_each_usage_event_is_charged_for_what_it_adds(self):
        charges = _Charges()
        proxy = _Proxy([_usage(100, 10), _tool_result(), _usage(250, 30),
                        _sse("chunk", {"text": "done"})])
        await _drain(_service(proxy, charges=charges), _req())
        assert charges.charged == [TokenUsage(100, 10), TokenUsage(150, 20)]

    async def test_a_turn_cut_short_has_paid_for_the_steps_it_took(self):
        charges = _Charges()
        proxy = _Proxy([_usage(100, 10), _tool_result()], hang=True)
        await _cut_after(_service(proxy, charges=charges), proxy, 2)
        assert charges.charged == [TokenUsage(100, 10)]

    def test_a_repeated_total_charges_nothing_more(self):
        meter = _Meter()
        assert meter.new(_usage(100, 10)) == TokenUsage(100, 10)
        assert meter.new(_usage(100, 10)) is None
        assert meter.new(_sse("chunk", {"text": "x"})) is None
        assert meter.new(_usage(130, 10)) == TokenUsage(30, 0)


class TestTheEngineReportsUsageBetweenSteps:
    """pydantic-ai updates the run's usage object in place; the engine sends it
    on as each model request that called tools ends."""

    def test_usage_so_far_is_sent_when_it_has_grown(self):
        live = SimpleNamespace(input_tokens=120, output_tokens=8, cache_read_tokens=0)
        state = {"live_usage": {"usage": live}}
        first = PydanticAIProxyClient._usage_so_far(state)  # pylint: disable=protected-access
        assert [json.loads(b.split("data: ", 1)[1]) for b in first] == [
            {"input_tokens": 120, "output_tokens": 8, "cached_tokens": 0}]
        # A second call in the same response (parallel tools) adds nothing.
        assert not PydanticAIProxyClient._usage_so_far(state)  # pylint: disable=protected-access
        live.input_tokens = 300
        assert PydanticAIProxyClient._usage_so_far(state)  # pylint: disable=protected-access

    def test_nothing_is_sent_before_the_first_request(self):
        assert not PydanticAIProxyClient._usage_so_far({})  # pylint: disable=protected-access
