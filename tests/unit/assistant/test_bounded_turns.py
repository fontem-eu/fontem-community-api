"""A turn ends: the step budget is applied, and a model that repeats itself
or ignores the withdrawal still produces an answer bubble, not an error.

Run against pydantic-ai itself with a scripted model (FunctionModel), so the
budget is checked where it bites: in the library's own run loop. The
behaviour this pins down is what timed out ASSIST-21/22/25 in the gates — a
1.7B repeating one calculator call until pydantic-ai's default of 50
requests, ~200 s, ended the turn in an error.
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
from pydantic_ai.usage import RunUsage  # noqa: E402

from src.assistant import local_models, tool_runtime  # noqa: E402
from src.assistant import pydantic_ai_client as pai  # noqa: E402
from src.assistant.calc_tools import CALC_TOOL_NAME  # noqa: E402
from src.assistant.service import VISITOR_STEPS  # noqa: E402
from src.assistant.turn_steps import (  # noqa: E402
    CALCULATOR_ONLY, CALCULATOR_STEPS, DEFAULT_STEPS, MAX_ITERATIONS, NO_MORE_TOOLS, StepBudget,
    repeated_call,
)

SCHEMA = {"type": "object", "properties": {"expr": {"type": "string"}},
          "required": ["expr"]}


async def _calc(expr: str) -> str:
    return f"error: name {expr!r} is not defined"


def _agent(stream_fn) -> Agent:
    tool = Tool.from_schema(function=_calc, name="calculate",
                            description="calculate", json_schema=SCHEMA)
    tool.prepare = pai.close_when_spent
    return Agent(FunctionModel(stream_function=stream_fn), tools=[tool])


async def _turn(agent) -> str:
    client = pai.PydanticAIProxyClient(local_url="http://llm")
    return "".join([e async for e in client._run(agent, "total?", 0.0)])  # pylint: disable=protected-access


def _model(call):
    """A scripted model: `call(n)` gives the n-th tool-call arguments while
    tools are offered (None to answer instead); answers once they are not."""
    offered: list[int] = []

    async def stream_fn(messages, info: AgentInfo):
        del messages
        offered.append(len(info.function_tools))
        args = call(len(offered)) if info.function_tools else None
        if args is None:
            yield "the answer"
        else:
            yield {0: DeltaToolCall(name="calculate", json_args=args)}
    return offered, stream_fn


@pytest.mark.asyncio
async def test_a_repeated_call_closes_the_tools_and_the_model_answers():
    offered, fn = _model(lambda n: '{"expr": "value_eur"}')
    body = await _turn(_agent(fn))
    # Three identical calls, then the tools are gone and the model answers.
    assert offered == [1, 1, 1, 0]
    assert "the answer" in body and "event: error" not in body


@pytest.mark.asyncio
async def test_new_arguments_run_until_the_step_budget_then_the_model_answers():
    offered, fn = _model(lambda n: f'{{"expr": "x{n}"}}')
    body = await _turn(_agent(fn))
    # run_step counts from 1: the MAX_ITERATIONS-th request is the one
    # without tools, so the whole turn is MAX_ITERATIONS requests.
    assert offered == [1] * (MAX_ITERATIONS - 1) + [0]
    assert "the answer" in body


@pytest.mark.asyncio
async def test_a_model_calling_a_withdrawn_tool_gets_a_reply_not_an_error():
    calls = {"n": 0}

    async def stream_fn(messages, info):
        del messages, info
        calls["n"] += 1
        yield {0: DeltaToolCall(name="calculate", json_args=f'{{"expr": "y{calls["n"]}"}}')}

    body = await _turn(_agent(stream_fn))
    assert pai.BUDGET_SPENT_REPLY in body
    assert "event: error" not in body
    assert calls["n"] <= pai.REQUEST_LIMIT


@pytest.mark.asyncio
async def test_other_model_misbehaviour_is_still_an_error():
    from pydantic_ai.exceptions import UnexpectedModelBehavior  # pylint: disable=import-outside-toplevel

    async def stream_fn(messages, info):
        del messages, info
        for _ in ():  # a yield, so this is a stream function like the others
            yield ""
        raise UnexpectedModelBehavior("Received empty model response")

    with pytest.raises(UnexpectedModelBehavior):
        await _turn(_agent(stream_fn))


def test_repeats_are_counted_on_canonical_arguments():
    from pydantic_ai.messages import ModelResponse, ToolCallPart  # pylint: disable=import-outside-toplevel
    same = [ModelResponse(parts=[ToolCallPart(tool_name="calculate", args=a)])
            for a in ('{"b": 1, "a": 2}', {"a": 2, "b": 1}, '{"a":2,"b":1}')]
    assert repeated_call(same, 3)
    assert not repeated_call(same[:2], 3)
    other = same[:2] + [ModelResponse(parts=[ToolCallPart(tool_name="search", args={"a": 2, "b": 1})])]
    assert not repeated_call(other, 3)


# ── what the model is told, and which tools a stage keeps open ───────────────

def _told(messages) -> list[str]:
    return [part.content for message in messages for part in getattr(message, "parts", ())
            if getattr(part, "part_kind", "") == "user-prompt" and isinstance(part.content, str)]


def _staged_agent(stream_fn, steps, names=("calculate", "record")) -> Agent:
    # pylint: disable=protected-access
    tools = []
    for name in names:
        tool = Tool.from_schema(function=_calc, name=name, description=name, json_schema=SCHEMA)
        tool.prepare = steps.prepare
        tools.append(tool)
    agent = Agent(FunctionModel(stream_function=stream_fn), tools=tools,
                  capabilities=[pai._stage_notices(steps, {})], retries=steps.retries)
    pai._require_tools(agent, steps)
    return agent


@pytest.mark.asyncio
async def test_the_request_without_tools_says_so_as_its_last_message():
    seen = []

    async def stream_fn(messages, info: AgentInfo):
        seen.append(_told(messages))
        if info.function_tools:
            yield {0: DeltaToolCall(name="calculate", json_args=f'{{"expr": "x{len(seen)}"}}')}
        else:
            yield "the answer"

    body = await _turn(_agent_told(stream_fn))
    assert "the answer" in body
    assert all(NO_MORE_TOOLS not in told for told in seen[:-1])
    assert seen[-1][-1] == NO_MORE_TOOLS


def _agent_told(stream_fn) -> Agent:
    return _staged_agent(stream_fn, StepBudget())


@pytest.mark.asyncio
@pytest.mark.parametrize("steps", [DEFAULT_STEPS, VISITOR_STEPS], ids=["account", "visitor"])
async def test_a_chat_turn_keeps_the_calculator_once_its_look_ups_close(steps):
    """A chat turn that spends its look-ups can still work out the figures
    its reply needs: the calculator stays for CALCULATOR_STEPS requests, the
    model is told why, and only then is nothing offered (2026-12-03)."""
    lookup = "mcp__gmr__query_graph"
    offered, told = [], []

    async def stream_fn(messages, info: AgentInfo):
        offered.append(sorted(t.name for t in info.function_tools))
        told.append(_told(messages)[-1])
        if not offered[-1]:
            yield "the answer"
        else:
            name = lookup if lookup in offered[-1] else CALC_TOOL_NAME
            yield {0: DeltaToolCall(name=name, json_args=f'{{"expr": "x{len(offered)}"}}')}

    body = await _turn(_staged_agent(stream_fn, steps, (lookup, CALC_TOOL_NAME)))
    with_every_tool = steps.lookups - 1
    assert offered == ([sorted([lookup, CALC_TOOL_NAME])] * with_every_tool
                       + [[CALC_TOOL_NAME]] * CALCULATOR_STEPS + [[]])
    assert told[with_every_tool] == CALCULATOR_ONLY
    assert told[-1] == NO_MORE_TOOLS
    assert "the answer" in body and "event: error" not in body


@pytest.mark.asyncio
async def test_closing_steps_keep_only_the_tools_that_finish_the_work():
    steps = StepBudget(lookups=3, closing_tools=frozenset({"record"}), closing_steps=2,
                       closing_directive="Stop looking and record.")
    offered, told = [], []

    async def stream_fn(messages, info: AgentInfo):
        offered.append(sorted(t.name for t in info.function_tools))
        told.append(_told(messages)[-1])
        if not info.function_tools:
            yield "the answer"
        else:
            yield {0: DeltaToolCall(name=offered[-1][-1], json_args=f'{{"expr": "x{len(offered)}"}}')}

    await _turn(_staged_agent(stream_fn, steps))
    assert offered == [["calculate", "record"]] * 2 + [["record"]] * 2 + [[]]
    assert told[1] == "total?"
    assert told[2] == told[3] == "Stop looking and record."
    assert told[4] == NO_MORE_TOOLS


@pytest.mark.asyncio
async def test_a_model_calling_a_closed_tool_still_reaches_the_request_without_tools():
    """What ended MiniMax's turns before their closing steps were used."""
    steps = StepBudget(lookups=2, closing_tools=frozenset({"record"}), closing_steps=2)
    offered = []

    async def stream_fn(messages, info: AgentInfo):
        del messages
        offered.append(len(info.function_tools))
        if info.function_tools:
            yield {0: DeltaToolCall(name="calculate", json_args=f'{{"expr": "x{len(offered)}"}}')}
        else:
            yield "the answer"

    body = await _turn(_staged_agent(stream_fn, steps))
    assert offered[-1] == 0 and "the answer" in body
    assert pai.BUDGET_SPENT_REPLY not in body


@pytest.mark.asyncio
async def test_a_reply_without_the_required_tool_is_sent_back_once():
    steps = StepBudget(required_tools=frozenset({"record"}), required_notice="Record first.")
    replies = []

    async def stream_fn(messages, info):
        del info
        retried = any("Record first." in told for told in _told(messages))
        recorded = any(getattr(part, "tool_name", "") == "record"
                       for message in messages for part in getattr(message, "parts", ()))
        replies.append((retried, recorded))
        if retried and not recorded:
            yield {0: DeltaToolCall(name="record", json_args='{"expr": "x"}')}
        else:
            yield "the answer"

    body = await _turn(_staged_agent(stream_fn, steps))
    assert replies[0] == (False, False)
    assert replies[-1][1] is True
    assert "the answer" in body


@pytest.mark.asyncio
async def test_a_model_that_never_calls_it_still_gets_its_reply_out():
    steps = StepBudget(required_tools=frozenset({"record"}), required_notice="Record first.")
    calls = []

    async def stream_fn(messages, info):
        del messages, info
        calls.append(1)
        yield "the answer"

    body = await _turn(_staged_agent(stream_fn, steps))
    assert len(calls) == 2
    assert "the answer" in body and pai.BUDGET_SPENT_REPLY not in body


# ── a tool call written out as text never reaches the reader ─────────────────

LEAK = 'Now the data. ]<]minimax[>[<tool_call>\n]<]minimax[>[<invoke name="q">'


def _feed(*pieces: str) -> str:
    gate = pai.MarkupGate()
    return "".join(gate.feed(piece) for piece in pieces) + gate.flush()


def test_the_gate_stops_at_the_markup():
    assert _feed(LEAK) == "Now the data."


@pytest.mark.parametrize("marker", pai.TOOL_MARKUP)
def test_the_gate_stops_at_a_marker_split_across_pieces(marker):
    assert _feed("Text ", marker[:3], marker[3:], " and the rest").strip() == "Text"


@pytest.mark.parametrize("text", ["A list [1] and <b>bold</b>", "ends with ]", "ends with <"])
def test_the_gate_lets_ordinary_text_through_whole(text):
    assert _feed(text[:4], text[4:]) == text


def test_a_new_part_starts_open_and_gets_what_the_last_one_held():
    gate = pai.MarkupGate()
    assert gate.feed("one <") == "one "
    assert gate.next_part() == "<"
    assert gate.feed(LEAK) == "Now the data."
    assert gate.feed("more") == ""
    assert gate.next_part() == ""
    assert gate.feed("two") == "two"


@pytest.mark.asyncio
async def test_a_turn_ending_in_markup_shows_the_reader_none_of_it():
    async def stream_fn(messages, info):
        del messages, info
        yield LEAK

    body = await _turn(_staged_agent(stream_fn, StepBudget()))
    assert "minimax" not in body and "invoke" not in body
    assert "Now the data." in body


@pytest.mark.asyncio
async def test_a_turn_out_of_steps_says_so_to_the_reader_and_to_whoever_keeps_it():
    async def stream_fn(messages, info):
        del messages, info
        yield {0: DeltaToolCall(name="nope", json_args='{"expr": "x"}')}

    body = await _turn(_agent(stream_fn))
    assert pai.BUDGET_SPENT_REPLY in body
    assert '"phase":"spent"' in body.replace(" ", "")


@pytest.mark.asyncio
async def test_sent_back_on_the_last_closing_step_it_can_still_call_the_required_tool():
    steps = StepBudget(lookups=2, closing_tools=frozenset({"record"}), closing_steps=1,
                       required_tools=frozenset({"record"}), required_notice="Record first.")
    offered = []

    async def stream_fn(messages, info: AgentInfo):
        del messages
        offered.append([t.name for t in info.function_tools])
        n = len(offered)
        if n == 1:
            yield {0: DeltaToolCall(name="calculate", json_args='{"expr": "x"}')}
        elif n == 3:
            yield {0: DeltaToolCall(name="record", json_args='{"expr": "y"}')}
        else:
            yield "the answer"

    body = await _turn(_staged_agent(stream_fn, steps))
    assert offered[1] == ["record"] and offered[2] == ["record"] and offered[3] == []
    assert "the answer" in body


def _short_reply(_ctx, text):
    return "Write the whole answer." if len(text) < 30 else None


@pytest.mark.asyncio
async def test_a_reply_a_check_refuses_is_sent_back_once():
    """Real runs stopped on "Now I'll add a chart and write the answer." """
    steps = StepBudget(lookups=4, reply_checks=(_short_reply,))
    calls = []

    async def stream_fn(messages, info):
        del info
        calls.append(any("Write the whole answer." in told for told in _told(messages)))
        yield "The whole answer, long enough to count." if calls[-1] else "Now I'll add a chart."

    body = await _turn(_staged_agent(stream_fn, steps))
    assert calls == [False, True]
    assert "The whole answer" in body


@pytest.mark.asyncio
async def test_a_reply_that_stays_short_still_gets_out():
    steps = StepBudget(lookups=4, reply_checks=(_short_reply,))
    calls = []

    async def stream_fn(messages, info):
        del messages, info
        calls.append(1)
        yield "Twelve."

    body = await _turn(_staged_agent(stream_fn, steps))
    assert len(calls) == 2
    assert "Twelve." in body and pai.BUDGET_SPENT_REPLY not in body


@pytest.mark.asyncio
async def test_a_check_whose_notice_changes_still_sends_back_only_once():
    def naming(_ctx, text):
        return f"Figures in {text}"
    steps = StepBudget(lookups=4, reply_checks=(naming,))
    calls = []

    async def stream_fn(messages, info):
        del messages, info
        calls.append(1)
        yield f"reply {len(calls)}"

    await _turn(_staged_agent(stream_fn, steps))
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_the_stream_says_a_reply_was_sent_back():
    steps = StepBudget(lookups=4, reply_checks=(_short_reply,))
    traced: list = []

    async def stream_fn(messages, info):
        del info
        again = any("Write the whole answer." in told for told in _told(messages))
        yield "The whole answer, long enough to count." if again else "Short."

    agent = _staged_agent(stream_fn, steps)
    agent._output_validators.clear()  # pylint: disable=protected-access
    pai._require_tools(agent, steps, traced)  # pylint: disable=protected-access
    await _turn(agent)
    assert any('"sent_back"' in item for item in traced)


@pytest.mark.asyncio
async def test_the_next_replys_first_words_come_after_it_was_sent_back():
    """Ahead of it, they count as the end of the reply sent back, and a corrected
    answer loses its opening."""
    steps = StepBudget(lookups=4, reply_checks=(_short_reply,))
    traced: list = []

    async def stream_fn(messages, info):
        del info
        again = any("Write the whole answer." in told for told in _told(messages))
        yield "The whole answer, long enough to count." if again else "Short."

    agent = _staged_agent(stream_fn, steps)
    agent._output_validators.clear()  # pylint: disable=protected-access
    pai._require_tools(agent, steps, traced)  # pylint: disable=protected-access
    client = pai.PydanticAIProxyClient(local_url="http://llm")
    # pylint: disable-next=protected-access
    body = "".join([e async for e in client._run(agent, "total?", 0.0, traced=traced)])
    assert body.index('"sent_back"') < body.index("The whole answer")
    assert body.index("Short.") < body.index('"sent_back"')


def test_only_finished_events_are_taken_from_the_queue():
    whole = pai._sse("status", {"phase": "sent_back"})  # pylint: disable=protected-access
    traced = [whole, {"tool": "x"}]
    assert pai.drain_whole_events(traced) == [whole]
    assert traced == [{"tool": "x"}]
    assert pai.drain_whole_events(None) == []


def test_a_budget_with_no_checks_finds_nothing_unfinished():
    assert not StepBudget().unfinished(None, "")


# ── what a turn is charged ──────────────────────────────────────────────

def _route(base_url):
    return tool_runtime.Route(base_url=base_url, api_key="k", model="m", local=False, timeout=1.0)


def test_a_provider_that_streams_running_totals_is_told_so(monkeypatch):
    """HOSTED_LLM_CONTINUOUS_USAGE: Nebius put the running total in every chunk."""
    # pylint: disable=protected-access
    monkeypatch.setenv("HOSTED_LLM_CONTINUOUS_USAGE", "true")
    assert pai._usage_settings(_route(local_models.hosted_base_url())) == {
        "openai_continuous_usage_stats": True}
    assert pai._usage_settings(_route(local_models.hosted_base_url() + "/")) == {
        "openai_continuous_usage_stats": True}


def test_a_provider_reporting_usage_once_is_not_sent_the_option():
    """Verda reports usage once, at the end of the stream: off unless configured."""
    # pylint: disable=protected-access
    assert not pai._usage_settings(_route(local_models.hosted_base_url()))


def test_nobody_else_is_sent_an_option_they_may_refuse():
    # pylint: disable=protected-access
    assert not pai._usage_settings(_route("https://api.openai.com/v1"))
    assert not pai._usage_settings(_route("http://llama-server:8080/v1"))


def test_usage_counts_include_the_cached_tokens():
    # pylint: disable=protected-access
    usage = RunUsage(input_tokens=100, output_tokens=7, cache_read_tokens=60)
    assert pai._usage_counts(usage) == {
        "input_tokens": 100, "output_tokens": 7, "cached_tokens": 60}
    assert pai._usage_counts(None) == {
        "input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}


@pytest.mark.asyncio
async def test_a_turn_stopped_by_its_budget_still_reports_what_it_spent():
    """No result to read the usage from, and every token was still paid for."""
    # pylint: disable=protected-access
    calls = {"n": 0}

    async def stream_fn(messages, info):
        del messages, info
        calls["n"] += 1
        yield {0: DeltaToolCall(name="calculate", json_args=f'{{"expr": "y{calls["n"]}"}}')}

    live_usage: dict = {}
    steps = StepBudget()
    tool = Tool.from_schema(function=_calc, name="calculate", description="calculate",
                            json_schema=SCHEMA)
    agent = Agent(FunctionModel(stream_function=stream_fn), tools=[tool],
                  capabilities=[pai._stage_notices(steps, live_usage)], retries=steps.retries)
    client = pai.PydanticAIProxyClient.__new__(pai.PydanticAIProxyClient)
    body = "".join([chunk async for chunk in client._run(
        agent, "q", 0.0, request_limit=2, live_usage=live_usage)])
    assert pai.BUDGET_SPENT_REPLY in body
    usage = next(block for block in body.split("\n\n") if block.startswith("event: usage"))
    assert json.loads(usage.split("data: ", 1)[1])["input_tokens"] > 0


@pytest.mark.asyncio
async def test_a_turn_that_fails_partway_still_reports_what_it_spent():
    # pylint: disable=protected-access
    calls = {"n": 0}

    async def stream_fn(messages, info):
        del messages, info
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("the provider went away")
        yield {0: DeltaToolCall(name="calculate", json_args='{"expr": "y"}')}

    live_usage: dict = {}
    steps = StepBudget()
    tool = Tool.from_schema(function=_calc, name="calculate", description="calculate",
                            json_schema=SCHEMA)
    agent = Agent(FunctionModel(stream_function=stream_fn), tools=[tool],
                  capabilities=[pai._stage_notices(steps, live_usage)], retries=steps.retries)
    client = pai.PydanticAIProxyClient.__new__(pai.PydanticAIProxyClient)
    out = []
    with pytest.raises(RuntimeError):
        async for chunk in client._run(agent, "q", 0.0, live_usage=live_usage):
            out.append(chunk)
    usage = next(block for block in out if block.startswith("event: usage"))
    assert json.loads(usage.split("data: ", 1)[1])["input_tokens"] > 0
