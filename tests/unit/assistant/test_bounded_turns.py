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

import pytest

pydantic_ai = pytest.importorskip("pydantic_ai")

# pylint: disable=wrong-import-position
from pydantic_ai import Agent  # noqa: E402
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel  # noqa: E402
from pydantic_ai.tools import Tool  # noqa: E402

from src.assistant import pydantic_ai_client as pai  # noqa: E402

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
    assert offered == [1] * (pai.MAX_ITERATIONS - 1) + [0]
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
    assert pai.repeated_call(same, 3)
    assert not pai.repeated_call(same[:2], 3)
    other = same[:2] + [ModelResponse(parts=[ToolCallPart(tool_name="search", args={"a": 2, "b": 1})])]
    assert not pai.repeated_call(other, 3)
