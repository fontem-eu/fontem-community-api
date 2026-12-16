"""A new fact check's turn: what the service sends the engine.

The prompt and the tools are sent with every request of the turn, so their size
is paid once per look-up. A new fact check gets a prompt of its own, without
the assistant's stories, navigation, stores and charts, and a smaller result
budget; editing an answer keeps the assistant's prompt, whose layers it needs.
"""
# pylint: disable=missing-function-docstring
from __future__ import annotations

import asyncio

from src.ask import harness
from src.assistant.repository import InMemoryAssistRepository
from src.assistant.service import AssistantService, ChatRequest, TurnLimits

BASE = "You are a test assistant. ## Data stories: how to write a story."


class _Recording:
    def __init__(self) -> None:
        self.payloads: list[dict] = []

    async def stream(self, payload):
        self.payloads.append(payload)
        yield "event: chunk\ndata: {\"text\": \"ok\"}\n\n"


def _turn(route: str, *, revising: bool = False) -> dict:
    proxy = _Recording()
    service = AssistantService(repo=InMemoryAssistRepository(), proxy_client=proxy,
                               base_system_prompt=BASE, turn_limits=TurnLimits(),
                               context_char_budget=8000)
    req = ChatRequest(user_id=None, conversation_key="ask", message="Is this correct?",
                      context_block="", ask_route=route, ask_revising=revising)

    async def drain():
        return [line async for line in service.answer_turn(req)]
    asyncio.run(drain())
    return proxy.payloads[0]


def test_a_new_fact_check_is_sent_its_own_prompt_and_a_smaller_result_budget():
    payload = _turn("fact_check")
    assert payload["system"] == harness.fact_check_prompt()
    assert "Data stories" not in payload["system"]
    assert payload["tool_chars"] <= harness.FACT_CHECK_TOOL_CHARS
    assert payload["ask_revising"] is False


def test_editing_a_fact_check_and_answering_a_question_keep_the_assistants_prompt():
    for payload in (_turn("fact_check", revising=True), _turn("research")):
        assert payload["system"].startswith(BASE)
        assert payload["system"] != harness.fact_check_prompt()
    assert _turn("fact_check", revising=True)["ask_revising"] is True
