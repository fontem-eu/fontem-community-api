"""A turn hands over to the user once it has put a decision to them.

The owner, 2026-11-20: "The stream of agent output should yield when a card
that requests user input is added. Right now the approve buttons/cards are
lost in the output stream of the agent." A card to apply, a query diff, a page
to open: from the moment one exists, the model is offered no tools and told to
hand over, so its card is the last thing in the stream, not something the
user has to scroll back up to find.

Run in pydantic-ai's own loop with a scripted model, like test_bounded_turns:
what is pinned is what the model is offered and told, request by request.
"""
from __future__ import annotations

# pylint: disable=missing-function-docstring

import json

import pytest

pydantic_ai = pytest.importorskip("pydantic_ai")

# pylint: disable=wrong-import-position
from pydantic_ai import Agent  # noqa: E402
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel  # noqa: E402
from pydantic_ai.tools import Tool  # noqa: E402

from src.assistant import pydantic_ai_client as pai  # noqa: E402
from src.assistant.turn_steps import HAND_OVER, NO_MORE_TOOLS, StepBudget, awaiting_user  # noqa: E402

SCHEMA = {"type": "object", "properties": {"x": {"type": "string"}}}

#: What each tool answers, as the runtime would: a card, a navigation ask,
#: an edit the server saved, a refused card, and an ordinary look-up.
RESULTS = {
    "replace_body": {"proposed": True, "action": "replace_body"},
    "insert_studio_plot": {"proposed": True, "action": "insert_studio_plot"},
    "navigate": {"ok": True, "navigated_to": "/about"},
    "saved_edit": {"saved": True, "story_id": "s-1"},
    "refused_card": {"error": "no plot 'p' in project 'q'"},
    "search": {"results": []},
}


def _agent(stream_fn) -> Agent:
    steps = StepBudget()
    tools = []
    for name, result in RESULTS.items():
        async def run(_answer=json.dumps(result), **_):
            return _answer
        tool = Tool.from_schema(function=run, name=name, description=name, json_schema=SCHEMA)
        tool.prepare = steps.prepare
        tools.append(tool)
    return Agent(FunctionModel(stream_function=stream_fn), tools=tools,
                 capabilities=[pai._stage_notices(steps, {})],  # pylint: disable=protected-access
                 retries=steps.retries)


def _told(messages) -> list[str]:
    return [part.content for message in messages for part in getattr(message, "parts", ())
            if getattr(part, "part_kind", "") == "user-prompt" and isinstance(part.content, str)]


def _scripted(first_step: list[str], then: list[str] | None = None):
    """A model that calls `first_step` (in parallel), then `then` while it
    still has tools, then answers. Records what each request offered and told."""
    requests: list[tuple[int, list[str]]] = []

    async def stream_fn(messages, info: AgentInfo):
        requests.append((len(info.function_tools), _told(messages)))
        n = len(requests)
        calls = first_step if n == 1 else (then or []) if n == 2 and info.function_tools else []
        if calls:
            yield {i: DeltaToolCall(name=name, json_args="{}") for i, name in enumerate(calls)}
        else:
            yield "Over to you: review the card."
    return requests, stream_fn


async def _turn(agent) -> str:
    client = pai.PydanticAIProxyClient(local_url="http://llm")
    return "".join([e async for e in client._run(agent, "write it", 0.0)])  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_a_card_ends_the_turn_with_a_hand_over():
    requests, fn = _scripted(["replace_body"], then=["search"])
    body = await _turn(_agent(fn))
    assert len(requests) == 2, "one request to propose, one to hand over"
    offered, told = requests[1]
    assert offered == 0, "no tool is offered once a card awaits the user"
    assert told[-1] == HAND_OVER
    assert "Over to you" in body


@pytest.mark.asyncio
async def test_a_page_to_open_ends_the_turn_too():
    requests, fn = _scripted(["navigate"], then=["search"])
    await _turn(_agent(fn))
    assert requests[1] == (0, requests[1][1]) and requests[1][1][-1] == HAND_OVER


@pytest.mark.asyncio
async def test_cards_proposed_together_all_reach_the_user_before_the_hand_over():
    """A body and its charts proposed in one step: every card is drawn,
    then the turn hands over. Ending after the first would lose the rest."""
    requests, fn = _scripted(["replace_body", "insert_studio_plot", "insert_studio_plot"])
    body = await _turn(_agent(fn))
    assert body.count('"tool":"insert_studio_plot"') == 2, "both chart cards reach the stream"
    assert body.count('"tool":"replace_body"') == 1
    assert len(requests) == 2
    assert requests[1][0] == 0


@pytest.mark.asyncio
async def test_an_edit_the_server_saved_decides_nothing_and_the_turn_goes_on():
    requests, fn = _scripted(["saved_edit"], then=["search"])
    await _turn(_agent(fn))
    assert requests[1][0] > 0, "tools stay offered after a saved edit"
    assert all(HAND_OVER not in told for _, told in requests)


@pytest.mark.asyncio
async def test_a_refused_card_decides_nothing_either():
    requests, fn = _scripted(["refused_card"], then=["search"])
    await _turn(_agent(fn))
    assert requests[1][0] > 0
    assert all(HAND_OVER not in told for _, told in requests)


def test_what_counts_as_a_decision():
    from pydantic_ai.messages import ModelRequest, ToolReturnPart  # pylint: disable=import-outside-toplevel

    def ret(content):
        return [ModelRequest(parts=[ToolReturnPart(tool_name="t", content=content)])]
    assert awaiting_user(ret(json.dumps({"proposed": True, "action": "set_title"})))
    assert awaiting_user(ret(json.dumps({"ok": True, "navigated_to": "/map", "turn_status": "x"})))
    assert not awaiting_user(ret(json.dumps({"ok": False, "error": "unknown page"})))
    assert not awaiting_user(ret(json.dumps({"saved": True})))
    assert not awaiting_user(ret("plain text result"))
    assert HAND_OVER != NO_MORE_TOOLS
