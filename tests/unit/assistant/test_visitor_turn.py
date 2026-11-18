"""What a signed-out visitor's chat turn is, since it can read the data.

Read-only tools, the read-only part of the prompt, a short step budget and no
memory. The owner's call of 2026-11-18. What these pin is the boundary: nothing
that writes is offered or dispatched, and the model is told what it can and
cannot do, because it answers from that (it promised a visitor searches it could
neither run nor remember).
"""
from __future__ import annotations

import asyncio
import json

import pytest

from src.api.di import _DEFAULT_SYSTEM_PROMPT
from src.assistant import calc_tools, engine_tools, studio_tools
from src.assistant.context import TurnLimits
from src.assistant.engine_tools import ANONYMOUS_TOOLS, OFFERED_BUILTINS, turn_tool_specs
from src.assistant.repository import InMemoryAssistRepository
from src.assistant.service import AssistantService, ChatRequest, VISITOR_STEPS
from src.assistant.system_prompt import BASE_SYSTEM_PROMPT, VISITOR_SYSTEM_PROMPT
from src.assistant.tool_runtime import ToolRuntime

ROUTES = [{"path": "/about", "description": "About"}]
READ_ONLY = {"navigate", "mcp__gmr__search_entities", "mcp__gmr__investigate_entity",
             "mcp__gmr__query_graph", "mcp__gmr__calculate", "get_doc", "get_schema"}


def _generated(*names):
    return [{"type": "function", "function": {"name": n, "description": "d",
                                              "parameters": {"type": "object", "properties": {}}}}
            for n in names]


class _Recording:
    def __init__(self) -> None:
        self.payloads: list[dict] = []

    async def stream(self, payload):
        self.payloads.append(payload)
        yield "event: chunk\ndata: {\"text\": \"ok\"}\n\n"


class _Schema:
    async def block(self) -> str:
        return "Graph schema: (Contract)-[:AWARDED_TO]->(Company)"


def _turn():
    proxy = _Recording()
    service = AssistantService(
        repo=InMemoryAssistRepository(), proxy_client=proxy,
        base_system_prompt=_DEFAULT_SYSTEM_PROMPT, turn_limits=TurnLimits(),
        context_char_budget=8000, schema_provider=_Schema())
    req = ChatRequest(user_id=None, conversation_key="k", message="hi", context_block="")

    async def drain():
        return [line async for line in service.turn(req)]
    lines = asyncio.get_event_loop().run_until_complete(drain())
    return proxy.payloads[0], lines


class TestTheSurface:
    def test_it_is_exactly_the_read_only_tools(self):
        assert ANONYMOUS_TOOLS == READ_ONLY
        offered = turn_tool_specs(_generated("get_doc", "get_schema", "contract_sectors"),
                                  True, ROUTES, anonymous=True)
        assert {t["function"]["name"] for t in offered} == READ_ONLY

    def test_a_tool_nobody_decided_on_is_withheld(self):
        offered = turn_tool_specs(_generated("contract_sectors"), True, ROUTES, anonymous=True)
        assert "contract_sectors" not in {t["function"]["name"] for t in offered}

    def test_the_calculator_is_the_python_one_where_the_sandbox_runs(self, monkeypatch):
        monkeypatch.setattr(calc_tools, "SANDBOX_URL", "http://sandbox:8002")
        offered = turn_tool_specs([], False, [], anonymous=True)
        calc = next(t["function"] for t in offered
                    if t["function"]["name"] == calc_tools.CALC_TOOL_NAME)
        assert "read_csv" in calc["description"]

    def test_the_studio_and_the_editor_stay_out_even_if_claimed(self):
        offered = {t["function"]["name"] for t in turn_tool_specs(
            [], True, ROUTES, anonymous=True, studio_editor=True)}
        assert not offered & {t["function"]["name"] for t in studio_tools.STUDIO_TOOLS}
        assert "mcp__gmr__replace_body" not in offered


WRITES = sorted({*(n for n in OFFERED_BUILTINS if n not in READ_ONLY),
                 *(t["function"]["name"] for t in studio_tools.STUDIO_TOOLS),
                 studio_tools.PROPOSE_QUERY_TOOL["function"]["name"]})


@pytest.mark.parametrize("name", WRITES)
def test_everything_else_is_refused_when_dispatched(name):
    """The second lock: what the model was offered is not what decides."""
    async def go():
        return await ToolRuntime(gmr_api_url="http://unreachable.invalid").dispatch(
            None, name, {}, studio=None, nav_routes=ROUTES, pending_nav=[],
            budget=[100_000], name_cache={}, allowed=engine_tools.ANONYMOUS_TOOLS)
    out, _ = asyncio.get_event_loop().run_until_complete(go())
    assert "signed-out" in json.loads(out)["error"]


class TestWhatTheModelIsTold:
    def test_the_same_rules_as_everyone(self):
        assert "## Data, not claims" in VISITOR_SYSTEM_PROMPT
        assert "## Grounding" in VISITOR_SYSTEM_PROMPT

    def test_nothing_about_what_needs_an_account(self):
        for studio_only in ("studio_run_query", "Exploration happens in the Data Studio"):
            assert studio_only in BASE_SYSTEM_PROMPT
            assert studio_only not in VISITOR_SYSTEM_PROMPT

    def test_it_is_sent_to_places_by_the_way_it_can_reach_them(self):
        assert "(query_graph with lang=sql, or a Studio query)" in BASE_SYSTEM_PROMPT
        assert "`osm.*` tables with SQL (query_graph with lang=sql)." in VISITOR_SYSTEM_PROMPT

    def test_it_knows_it_has_no_memory_and_makes_no_promises(self):
        text = " ".join(VISITOR_SYSTEM_PROMPT.split())
        assert "No earlier message reaches you" in text
        assert "Never end by offering to look something up later" in text
        assert 'reread your last answer' not in text


class TestTheTurn:
    def test_it_carries_the_visitor_prompt_and_the_schema(self):
        payload, _ = _turn()
        assert "This visitor is not signed in" in payload["system"]
        assert "(Contract)-[:AWARDED_TO]->(Company)" in payload["system"]
        assert "studio_run_query" not in payload["system"]

    def test_it_is_bounded_tighter_than_an_accounts(self):
        payload, _ = _turn()
        assert payload["steps"] is VISITOR_STEPS
        assert VISITOR_STEPS.lookups < engine_steps_default()
        assert "tool_chars" not in payload, "tool output stays at the floor"

    def test_it_says_what_it_is(self):
        _, lines = _turn()
        meta = next(line for line in lines if line.startswith("event: meta"))
        assert "look up Dargle's public data" in meta
        assert "does not remember" in meta


def engine_steps_default() -> int:
    from src.assistant.turn_steps import DEFAULT_STEPS  # pylint: disable=import-outside-toplevel
    return DEFAULT_STEPS.lookups
