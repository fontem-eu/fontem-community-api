"""The second executor, and the properties that make it comparable.

A second engine is only useful if it is swappable. If the two disagree about
which tools the model is offered, or emit different SSE events, then running
the battery against each measures the difference between the harnesses rather
than the difference between the loops — which is the whole reason for having
two.

These tests do not exercise LangGraph itself (that is its own test suite).
They pin the seams: the flag, the tool surface, the failure mode when the
dependency is absent, and the SSE vocabulary.
"""
import pathlib

import pytest

from src.assistant import generated_tools
from src.assistant import langgraph_client as lg
from src.assistant.engine_tools import turn_tool_specs
from src.assistant import tool_budget
from src.assistant import navigation
from src.assistant.tool_runtime import _turn_tools, resolve_route


def test_engine_is_off_unless_explicitly_selected(monkeypatch):
    """The native loop stays the default until the two have been compared."""
    monkeypatch.delenv(lg.ENGINE_ENV, raising=False)
    assert lg.engine_selected() is False
    monkeypatch.setenv(lg.ENGINE_ENV, "native")
    assert lg.engine_selected() is False
    monkeypatch.setenv(lg.ENGINE_ENV, "langgraph")
    assert lg.engine_selected() is True
    monkeypatch.setenv(lg.ENGINE_ENV, "  LangGraph  ")
    assert lg.engine_selected() is True, "flag should tolerate case and spaces"


def _names(specs):
    return [s["function"]["name"] for s in specs]


def test_tool_surface_matches_the_native_engine_exactly():
    """Same tools, same order, or a comparison measures the wrong thing.

    Order is asserted, not just membership: navigate leads the array
    deliberately. With it appended last the 4B stopped calling it at all —
    no error, just silence — so position is behaviour here, not style.
    """
    routes = [{"path": "/map", "description": "Atlas"}]
    for has_editor in (True, False):
        native = _names(_turn_tools(routes, has_editor))
        mine = _names(turn_tool_specs([], has_editor, routes))
        assert mine == native, f"surface drifted at has_editor={has_editor}"


def test_document_tools_reach_stories_from_any_page():
    """Since 2026-11-20 a story need not be open to be read or written: the
    full surface offers the document tools with or without an editor. A
    compact model still gets them only with one -- its width is the limit
    small models were measured to cope with.

    propose_edit stays retired from the advertised surface (it joins
    find_paths: implemented for stored conversations, not offered).
    """
    routes = [{"path": "/map", "description": "Atlas"}]
    with_editor = _names(turn_tool_specs([], True, routes))
    without = _names(turn_tool_specs([], False, routes))
    compact_without = _names(turn_tool_specs([], False, routes, compact=True))
    for tool in ("mcp__gmr__read_document", "mcp__gmr__replace_body",
                 "mcp__gmr__insert_widget", "mcp__gmr__list_stories",
                 "mcp__gmr__create_story"):
        assert tool in with_editor
        assert tool in without
        assert tool not in compact_without
    assert "mcp__gmr__propose_edit" not in with_editor


def test_navigate_is_offered_only_when_the_client_sent_a_site_map():
    """A navigate tool with no routes can only produce dead links."""
    assert navigation.NAVIGATE_TOOL_NAME in _names(
        turn_tool_specs([], True, [{"path": "/map", "description": "Atlas"}]))
    assert navigation.NAVIGATE_TOOL_NAME not in _names(
        turn_tool_specs([], True, []))


def test_the_shared_tool_budget_is_the_same_object():
    """Not a re-derived constant.

    A different cap in each engine would make them incomparable on the same
    fixture, and would reintroduce the overflow this budget exists to stop.
    """
    assert lg.tool_budget is tool_budget


@pytest.mark.asyncio
async def test_missing_message_fails_the_same_way_as_the_native_engine():
    client = lg.LangGraphProxyClient(local_url="http://llm")
    events = [e async for e in client.stream({})]
    assert any('"error"' in e and "Missing message" in e for e in events)


@pytest.mark.asyncio
async def test_an_unconfigured_model_is_reported_not_crashed(monkeypatch):
    """Fails the turn legibly rather than raising into the SSE stream."""
    monkeypatch.delenv("HOSTED_LLM_API_KEY", raising=False)
    client = lg.LangGraphProxyClient(local_url="")
    events = [e async for e in client.stream({"message": "hi"})]
    body = "".join(events)
    assert "event: error" in body
    assert "not configured" in body
    assert body.rstrip().endswith("event: done\ndata: {}"), \
        "the stream must terminate even when the turn fails"


@pytest.mark.asyncio
async def test_a_missing_dependency_degrades_to_an_error_event(monkeypatch, platform_key):  # pylint: disable=unused-argument
    """An uninstalled extra must not take the service down.

    The import is deferred precisely so this surfaces on the turn that
    needed it, as a message the panel can render, rather than as an
    ImportError at app start.
    """
    def boom():
        raise lg.LangGraphUnavailable("No module named 'langchain'")
    monkeypatch.setattr(lg, "_import_langchain", boom)
    client = lg.LangGraphProxyClient(local_url="http://llm")
    body = "".join([e async for e in client.stream({"message": "hi"})])
    assert "event: error" in body
    assert "langgraph engine unavailable" in body
    assert "event: done" in body


def test_di_selects_the_engine_from_the_environment(monkeypatch):
    """The switch is real, not just a function nobody calls."""
    # pylint: disable=import-outside-toplevel
    from src.api.di import AssistantProvider
    monkeypatch.setenv("LLM_PROVIDER", "mistral")
    monkeypatch.setenv("LOCAL_LLM_URL", "http://llm")

    monkeypatch.setenv(lg.ENGINE_ENV, "langgraph")
    assert isinstance(AssistantProvider().proxy_client(), lg.LangGraphProxyClient)

    monkeypatch.delenv(lg.ENGINE_ENV)
    assert not isinstance(AssistantProvider().proxy_client(), lg.LangGraphProxyClient)


@pytest.mark.asyncio
async def test_a_byok_turn_is_served_here_not_handed_to_a_loop_that_is_gone():
    """Never silently downgrade someone spending their own key.

    This used to delegate to the hand-written executor. That executor was
    decommissioned — and it sent every provider's key to Mistral's URL, so
    an OpenAI key could only ever come back 401. The turn is routed here
    now, and routing is asserted directly in test_turn_routing.py.
    """
    client = lg.LangGraphProxyClient(local_url="http://llm", model="platform-default")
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


def test_the_model_id_is_resolved_to_the_name_the_server_serves(small_local_model):
    """A router serves "qwen3-4b-q4_k_m", not "qwen3-4b".

    Passing the id straight through is a 400 from llama-server, and it took
    the assistant down in production the moment this executor was switched
    on: the flag was correct, the env was correct, and every turn failed.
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
    # and the executor must take the model from the route, not re-derive it
    src = pathlib.Path(lg.__file__).read_text("utf-8")
    assert "resolve_route(" in src
    assert "route.model" in src


def _fake_langgraph(monkeypatch):
    """The engine with LangChain and the spec fetch replaced. Returns the
    tool lists each agent was built with, and the fetches that ran."""
    built: list = []
    fetched: list = []

    class _NoEvents:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    class _Agent:  # pylint: disable=too-few-public-methods
        def astream(self, *args, **kwargs):
            del args, kwargs
            return _NoEvents()

    def create_agent(model, tools, system_prompt):
        del model, system_prompt
        built.append([t.name for t in tools])
        return _Agent()

    class _Tool:  # pylint: disable=too-few-public-methods
        def __init__(self, name, **kwargs):
            del kwargs
            self.name = name

    async def fetch_tools(client, api_url):
        del client
        fetched.append(api_url)
        return []

    monkeypatch.setattr(lg, "_import_langchain", lambda: (
        create_agent, _Tool, lambda **k: None))
    monkeypatch.setattr(generated_tools, "fetch_tools", fetch_tools)
    return built, fetched


@pytest.mark.asyncio
async def test_a_summarisation_call_reaches_the_model_with_no_tools(monkeypatch, platform_key):  # pylint: disable=unused-argument
    """Same rule as the pydantic-ai executor, asserted here because a test of
    a shared helper passes while every caller ignores it."""
    built, fetched = _fake_langgraph(monkeypatch)
    client = lg.LangGraphProxyClient(local_url="http://llm")

    body = "".join([e async for e in client.stream(
        {"message": "New material…", "system": "You compress…",
         "has_editor": False, "tools": False})])

    assert "event: error" not in body
    assert built == [[]], "the summariser must be offered no tools"
    assert not fetched, "and no tool spec is worth fetching for it"


@pytest.mark.asyncio
async def test_an_ordinary_turn_still_gets_its_tools(monkeypatch, platform_key):  # pylint: disable=unused-argument
    built, _ = _fake_langgraph(monkeypatch)
    client = lg.LangGraphProxyClient(local_url="http://llm")

    _ = [e async for e in client.stream({"message": "hi", "has_editor": False})]

    assert built and "mcp__gmr__search_entities" in built[0]
