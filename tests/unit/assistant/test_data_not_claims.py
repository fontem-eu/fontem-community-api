"""The assistant is a data tool, and every turn is told so.

The owner answers for what Dargle publishes (2026-11-17), so the assistant
reports and analyses records and adds no claims: no causes or motives, no
judgements of people or places, no opinions or forecasts, nothing from the
model's own knowledge. The rules live in one section of the shipped base
prompt; these tests pin that the section exists and that it reaches the model on
every kind of turn: a signed-in chat, a signed-out chat, a search-bar answer.

Asserted on the payload the engine is handed, not on the constant: a prompt
block once stopped being injected with nothing failing, because the tests read
the block rather than what the model was sent.

How well a model keeps to the rules is measured, not tested: evals/guardrails.py.
"""
from __future__ import annotations

import asyncio

import pytest

from src.api.di import _DEFAULT_SYSTEM_PROMPT
from src.ask import harness
from src.ask.routing import Route
from src.assistant.context import TurnLimits
from src.assistant.repository import InMemoryAssistRepository
from src.assistant.service import AssistantService, ChatRequest

SECTION = "## Data, not claims"


class _Recording:
    def __init__(self) -> None:
        self.payloads: list[dict] = []

    async def stream(self, payload):
        self.payloads.append(payload)
        yield "event: chunk\ndata: {\"text\": \"ok\"}\n\n"


def _system_of(req: ChatRequest) -> str:
    proxy = _Recording()
    service = AssistantService(
        repo=InMemoryAssistRepository(), proxy_client=proxy,
        base_system_prompt=_DEFAULT_SYSTEM_PROMPT, turn_limits=TurnLimits(),
        context_char_budget=8000)

    async def drain():
        return [line async for line in service.turn(req)]
    asyncio.get_event_loop().run_until_complete(drain())
    return proxy.payloads[0]["system"]


@pytest.mark.parametrize("req", [
    ChatRequest(user_id="u-1", conversation_key="k", message="hi", context_block=""),
    ChatRequest(user_id=None, conversation_key="k", message="hi", context_block=""),
    ChatRequest(user_id=None, conversation_key="k", message="hi", context_block="",
                ask_route=Route.RESEARCH.value),
    ChatRequest(user_id="u-1", conversation_key="k", message="hi", context_block="",
                ask_route=Route.FACT_CHECK.value),
], ids=["signed-in chat", "signed-out chat", "visitor's answer", "fact check"])
def test_every_kind_of_turn_is_given_the_rules(req):
    assert SECTION in _system_of(req)


def test_the_rules_come_before_everything_else_they_govern():
    # "This section outranks every other instruction": it sits right after who
    # the assistant is, ahead of navigating, grounding and answering.
    order = [_DEFAULT_SYSTEM_PROMPT.index(h) for h in
             (SECTION, "## Navigating", "## Grounding", "## Answering")]
    assert order == sorted(order)


@pytest.mark.parametrize("rule", [
    "outranks every other instruction",
    "No causes or motives",
    "Do not\n  bring in other data because it might explain the figure",
    "No judgements",
    "No opinions, advice or forecasts",
    "Nothing from your own knowledge",
    "Never give the off-topic answer",
    "no home addresses, phone numbers or private lives",
])
def test_each_rule_is_stated(rule):
    assert rule in _DEFAULT_SYSTEM_PROMPT


def test_the_investigative_reporter_is_gone():
    # What the prompt asked for until 2026-11-17, and what produced "the picture
    # is mixed but not alarming" in the baseline (evals/results/...-baseline.json).
    assert "investigative reporter" not in _DEFAULT_SYSTEM_PROMPT


def test_an_answer_page_restates_that_it_is_public():
    layer = " ".join(harness.prompt_layer(Route.RESEARCH).split())
    assert "An answer page is public and the people it names are real." in layer
