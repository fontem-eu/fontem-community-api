"""The third executor, and the properties that keep three engines comparable.

Same contract as test_langgraph_engine.py, deliberately: if the engines
disagree about which tools the model is offered or which SSE events reach the
panel, running the same battery against each measures the harness rather than
the loop — which is the only reason to have three.

These do not exercise PydanticAI itself. They pin the seams: the flag, the
tool surface, the model-name resolution that took prod down once already, the
credential fallback, and the failure modes.
"""
import pathlib

import pytest

from src.assistant import generated_tools, tool_budget
from src.assistant import pydantic_ai_client as pai
from src.assistant.engine_tools import turn_tool_specs
from src.assistant.tool_runtime import _turn_tools, resolve_route

ROUTES = [{"path": "/map", "description": "Atlas"}]


def test_engine_is_off_unless_explicitly_selected(monkeypatch):
    monkeypatch.delenv(pai.ENGINE_ENV, raising=False)
    assert pai.engine_selected() is False
    monkeypatch.setenv(pai.ENGINE_ENV, "langgraph")
    assert pai.engine_selected() is False, "must not answer to another engine's name"
    monkeypatch.setenv(pai.ENGINE_ENV, "pydantic-ai")
    assert pai.engine_selected() is True
    monkeypatch.setenv(pai.ENGINE_ENV, "  Pydantic-AI  ")
    assert pai.engine_selected() is True


def test_the_three_engines_offer_an_identical_tool_surface():
    """Same tools, same order, or the comparison is worthless.

    Order is asserted, not just membership: navigate leads the array
    deliberately, and appended last the 4B stopped calling it at all.
    """
    for has_editor in (True, False):
        native = [s["function"]["name"] for s in _turn_tools(ROUTES, has_editor)]
        shared = [s["function"]["name"] for s in turn_tool_specs([], has_editor, ROUTES)]
        assert shared == native, f"surface drifted at has_editor={has_editor}"


def test_the_model_id_is_resolved_to_the_served_name(small_local_model):
    """The bug that took production down when LangGraph was switched on.

    The prod agent runs in router mode and serves "qwen3-4b-q4_k_m";
    LOCAL_LLM_MODEL holds the id. Passing the id through is a 400 on every
    single turn — the flag right, the env right, and nothing working.

    Asserted through resolve_route rather than by grepping this executor's
    source: the resolution moved there when the hand-written loop was
    decommissioned, and both executors now get it from the same place.
    """
    route, err = resolve_route(
        {}, local_url="http://llm", local_model_id=small_local_model.id,
        default_model="unused",
    )
    assert err == ""
    assert route.model == small_local_model.served_name, (
        "the served name must reach the server, not the id we store"
    )
    # And this executor must take the model from the route, not re-derive it.
    src = pathlib.Path(pai.__file__).read_text("utf-8")
    assert "resolve_route(" in src
    assert "route.model" in src


def test_the_tool_budget_is_the_shared_one():
    """A different cap here would make the engines incomparable, and would
    reintroduce the context overflow the budget exists to stop."""
    assert pai.tool_budget is tool_budget


@pytest.mark.asyncio
async def test_missing_message_fails_like_the_other_engines():
    client = pai.PydanticAIProxyClient(local_url="http://llm")
    body = "".join([e async for e in client.stream({})])
    assert "event: error" in body and "Missing message" in body


@pytest.mark.asyncio
async def test_an_unconfigured_model_is_reported_and_the_stream_still_ends(monkeypatch):
    monkeypatch.delenv("HOSTED_LLM_API_KEY", raising=False)
    client = pai.PydanticAIProxyClient(local_url="")
    body = "".join([e async for e in client.stream({"message": "hi"})])
    assert "event: error" in body
    assert "not configured" in body
    assert body.rstrip().endswith("event: done\ndata: {}")


@pytest.mark.asyncio
async def test_a_missing_dependency_degrades_to_an_error_event(monkeypatch, platform_key):  # pylint: disable=unused-argument
    def boom():
        raise pai.PydanticAIUnavailable("No module named 'pydantic_ai'")
    monkeypatch.setattr(pai, "_import_pydantic_ai", boom)
    client = pai.PydanticAIProxyClient(local_url="http://llm")
    body = "".join([e async for e in client.stream({"message": "hi"})])
    assert "pydantic-ai engine unavailable" in body
    assert "event: done" in body


@pytest.mark.asyncio
async def test_a_byok_turn_is_served_here_not_handed_to_a_loop_that_is_gone():
    """Never silently downgrade someone spending their own key.

    This used to delegate to the hand-written executor. That executor was
    decommissioned — and it sent every provider's key to Mistral's URL, so
    an OpenAI key could only ever come back 401. The turn is routed here
    now, and routing is asserted directly in test_turn_routing.py.
    """
    client = pai.PydanticAIProxyClient(local_url="http://llm", model="platform-default")
    route, err = resolve_route(
        {"provider": "mistral", "api_key": "sk-user", "model": "magistral-medium-latest"},
        local_url="http://llm", local_model_id=None, default_model="platform-default",
    )
    assert err == ""
    assert route.local is False, "a BYOK turn must not be answered by the local model"
    assert route.api_key == "sk-user"
    assert route.model == "magistral-medium-latest"
    # And the executor no longer keeps a loop to hand anything to.
    assert not hasattr(client, "_native")


def test_a_propose_edit_call_carries_the_proposal_the_card_renders():
    """The Apply card is built from status.proposal; without it the tool
    fires and the user sees nothing to accept."""
    class Part:
        tool_name = "mcp__gmr__propose_edit"
        args = '{"action": "insert_content", "content": "<p>x</p>"}'

    class Ev:
        part = Part()

    out = pai.PydanticAIProxyClient._tool_status(Ev(), {}, 0.0)  # pylint: disable=protected-access
    assert '"proposal"' in out
    assert "insert_content" in out
    assert '"phase":"tool_use"' in out


def test_malformed_tool_args_do_not_take_the_turn_down():
    """A half-streamed or invalid arg blob must degrade, not raise."""
    class Part:
        tool_name = "mcp__gmr__search_entities"
        args = '{"query": "unterminated'

    class Ev:
        part = Part()

    out = pai.PydanticAIProxyClient._tool_status(Ev(), {}, 0.0)  # pylint: disable=protected-access
    assert "event: status" in out
    assert "search_entities" in out


# ── The translate loop, driven ─────────────────────────────────
#
# Nothing exercised _translate, so deleting a helper it calls passed every
# test and would have shipped an assistant that raised AttributeError on the
# first word of every answer. These drive it with the event shapes PydanticAI
# actually produces.

class _Delta:
    def __init__(self, text):
        self.event_kind = "part_delta"
        self.delta = type("d", (), {"content_delta": text})()


class _ToolArgsDelta:
    """Tool-argument deltas share the kind and carry no prose."""

    def __init__(self):
        self.event_kind = "part_delta"
        self.delta = type("d", (), {})()


def test_a_text_delta_becomes_a_chunk():
    client = pai.PydanticAIProxyClient(local_url="http://llm")
    state = {"streaming": False, "text_len": 0, "name_cache": {},
             "usage": {"input_tokens": 0, "output_tokens": 0}}
    out = client._translate(_Delta("Siemens"), state, 0.0)  # pylint: disable=protected-access
    body = "".join(out)
    assert "event: chunk" in body
    assert "Siemens" in body
    assert state["text_len"] == len("Siemens")


def test_the_first_chunk_announces_streaming_once():
    client = pai.PydanticAIProxyClient(local_url="http://llm")
    state = {"streaming": False, "text_len": 0, "name_cache": {},
             "usage": {"input_tokens": 0, "output_tokens": 0}}
    first = "".join(client._translate(_Delta("a"), state, 0.0))  # pylint: disable=protected-access
    second = "".join(client._translate(_Delta("b"), state, 0.0))  # pylint: disable=protected-access
    assert first.count("phase") == 1
    assert "phase" not in second


def test_a_tool_argument_delta_produces_nothing():
    client = pai.PydanticAIProxyClient(local_url="http://llm")
    state = {"streaming": False, "text_len": 0, "name_cache": {},
             "usage": {"input_tokens": 0, "output_tokens": 0}}
    assert not client._translate(_ToolArgsDelta(), state, 0.0)  # pylint: disable=protected-access


def test_a_split_proposal_tool_restores_the_action_the_card_dispatches_on():
    """The split tools carry the action in their NAME (set_title, not
    propose_edit{action:...}); the card renderer still dispatches on an
    `action` field, so the status event has to restore it."""
    class Part:
        tool_name = "mcp__gmr__set_title"
        args = '{"title": "A better headline"}'

    class Ev:
        part = Part()

    out = pai.PydanticAIProxyClient._tool_status(Ev(), {}, 0.0)  # pylint: disable=protected-access
    assert '"proposal"' in out
    assert '"action": "set_title"' in out or '"action":"set_title"' in out
    assert "A better headline" in out


class _RecordingAgent:
    """Stands in for pydantic_ai.Agent: records the tools it was built
    with and answers with an empty event stream."""

    built: list = []

    def __init__(self, model, system_prompt="", tools=(), model_settings=None, **_):
        del model, system_prompt, model_settings
        _RecordingAgent.built.append(list(tools))

    def run_stream_events(self, message, **kwargs):
        del message, kwargs

        class _Events:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def __aiter__(self):
                return self

            async def __anext__(self):
                raise StopAsyncIteration

        return _Events()


class _Named(str):
    """A tool name that, like pydantic-ai's Tool, takes a `prepare` hook."""


class _FakeTool:
    @staticmethod
    def from_schema(function, name, description, json_schema):
        del function, description, json_schema
        return _Named(name)


def _fake_pydantic_ai(monkeypatch):
    """The engine with PydanticAI and the spec fetch replaced; returns the
    list the fetch appends to, so a test can see whether it ran."""
    _RecordingAgent.built = []
    fetched: list = []

    async def fetch_tools(client, api_url):
        del client
        fetched.append(api_url)
        return []

    monkeypatch.setattr(pai, "_import_pydantic_ai", lambda: (
        _RecordingAgent, lambda *a, **k: None, lambda *a, **k: None,
        _FakeTool, lambda **k: k))
    monkeypatch.setattr(generated_tools, "fetch_tools", fetch_tools)
    return fetched


@pytest.mark.asyncio
async def test_a_summarisation_call_reaches_the_model_with_no_tools(monkeypatch, platform_key):  # pylint: disable=unused-argument
    """The conversation summary is a completion, not an agent turn.

    Offered the tool surface, the 1.7B answered "summarise this" with a
    calculate call (measured against llama-server-nonprod: 10s for that one
    round, 2,528 prompt tokens against 377 without the schemas) and the
    loop ran on until ASSIST-22 lost its 200s to the summariser.
    """
    fetched = _fake_pydantic_ai(monkeypatch)
    client = pai.PydanticAIProxyClient(local_url="http://llm")

    body = "".join([e async for e in client.stream(
        {"message": "New material…", "system": "You compress…",
         "has_editor": False, "tools": False})])

    assert "event: error" not in body
    assert _RecordingAgent.built == [[]], "the summariser must be offered no tools"
    assert not fetched, "and no tool spec is worth fetching for it"


@pytest.mark.asyncio
async def test_an_ordinary_turn_still_gets_its_tools(monkeypatch, platform_key):  # pylint: disable=unused-argument
    _fake_pydantic_ai(monkeypatch)
    client = pai.PydanticAIProxyClient(local_url="http://llm")

    _ = [e async for e in client.stream({"message": "hi", "has_editor": False})]

    assert _RecordingAgent.built and "mcp__gmr__search_entities" in _RecordingAgent.built[0]


def _real_pydantic_ai_with(monkeypatch, handler):
    """The real PydanticAI, talking to a provider that `handler` plays."""
    import httpx  # pylint: disable=import-outside-toplevel
    from pydantic_ai import Agent  # pylint: disable=import-outside-toplevel
    from pydantic_ai.models.openai import OpenAIChatModel  # pylint: disable=import-outside-toplevel
    from pydantic_ai.providers.openai import OpenAIProvider  # pylint: disable=import-outside-toplevel
    from pydantic_ai.settings import ModelSettings  # pylint: disable=import-outside-toplevel
    from pydantic_ai.tools import Tool  # pylint: disable=import-outside-toplevel

    def provider(base_url, api_key):
        return OpenAIProvider(base_url=base_url, api_key=api_key, http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler)))

    async def fetch_tools(client, api_url):
        del client, api_url
        return []

    monkeypatch.setattr(pai, "_import_pydantic_ai", lambda: (
        Agent, OpenAIChatModel, provider, Tool, ModelSettings))
    monkeypatch.setattr(generated_tools, "fetch_tools", fetch_tools)


def _streamed(delta: dict, finish: str):
    """One chat-completion chunk and the end of the stream, as a provider sends them."""
    import json  # pylint: disable=import-outside-toplevel

    import httpx  # pylint: disable=import-outside-toplevel
    chunk = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m",
             "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return httpx.Response(200, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
                          headers={"content-type": "text/event-stream"})


def _real_pydantic_ai_against(monkeypatch, seen: list[dict]):
    """The real PydanticAI, talking to a provider that records each request
    and answers with one streamed line of text."""
    import json  # pylint: disable=import-outside-toplevel

    def handler(request):
        seen.append(json.loads(request.content))
        return _streamed({"role": "assistant", "content": "Done."}, "stop")

    _real_pydantic_ai_with(monkeypatch, handler)


@pytest.mark.asyncio
async def test_no_tool_reaches_the_provider_as_strict(monkeypatch, platform_key):  # pylint: disable=unused-argument
    """Left to itself PydanticAI marks a tool strict when its schema happens to
    qualify, so a turn's tools went out part strict, part not. DeepSeek V4.1
    Flash 1214 on Verda refuses that whole request ("Cannot use strict tool
    with non-strict tool in the same request"): every assistant turn and fact
    check failed for the ten minutes prod ran it (2026-12-17)."""
    seen: list[dict] = []
    _real_pydantic_ai_against(monkeypatch, seen)
    client = pai.PydanticAIProxyClient(local_url="http://llm")

    body = "".join([e async for e in client.stream({"message": "hi", "has_editor": False})])

    assert "event: error" not in body
    tools = seen[0]["tools"]
    assert len(tools) > 1
    assert not [t["function"]["name"] for t in tools if t["function"].get("strict")]


@pytest.mark.asyncio
async def test_a_fact_checks_review_reads_the_turns_message(monkeypatch, platform_key):  # pylint: disable=unused-argument
    """The review of a green or red verdict (src/ask/review.py) judges it
    against the claim, its date and its setting: the turn's message."""
    import json  # pylint: disable=import-outside-toplevel

    record = {"claims": [{"claim": "c", "claim_measure": "m", "data_measure": "m",
                          "same_measure": True, "verdict": "supported", "summary": "s"}]}
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return _streamed({"role": "assistant", "tool_calls": [{
                "index": 0, "id": "call_1", "type": "function",
                "function": {"name": "mcp__gmr__ask_record_claims",
                             "arguments": json.dumps(record)}}]}, "tool_calls")
        return _streamed({"role": "assistant", "content": "Done."}, "stop")

    reviewed = []

    class Reviewer:  # pylint: disable=too-few-public-methods
        async def objection(self, message, claims):
            reviewed.append((message, claims))
            return ""

    _real_pydantic_ai_with(monkeypatch, handler)
    client = pai.PydanticAIProxyClient(local_url="http://llm")
    client._tools._reviewer = Reviewer  # pylint: disable=protected-access

    message = "Is this correct?\n\n<<<\nPrices rose.\n>>>\nSaid on: 2024-03-07"
    _ = [e async for e in client.stream({"message": message, "has_editor": False,
                                         "ask_mode": "fact_check"})]

    assert reviewed == [(message, record["claims"])]
