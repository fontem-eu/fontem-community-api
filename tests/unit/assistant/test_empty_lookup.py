"""A look-up that comes back with nothing says so.

While a service restarts, the mesh answers for it with an empty body. That reached
the model as a result, an empty one, followed by a note that it had been saved to
a file: promote 2937, when chaos-pod-kill took testing's only fontem-api away for
63 s and ASSIST-27 read "raw=\n[saved as q1.json ...]". An empty result reads as
"nothing found", which on this platform is a claim about the world.
"""
from __future__ import annotations

# pylint: disable=missing-function-docstring,protected-access

import asyncio
import json

import httpx
import pytest

from src.assistant import calc_tools, tool_budget
from src.assistant.tool_runtime import EMPTY_RESULT, ToolRuntime

SEARCH = "mcp__gmr__search_entities"


def _dispatch(raw: str, budget=None) -> str:
    runtime = ToolRuntime(gmr_api_url="http://fake")

    async def execute(_client, _name, _args):
        return raw
    runtime.execute_tool = execute  # type: ignore[method-assign]
    result, _ = asyncio.run(runtime.dispatch(
        None, SEARCH, {"query": "Siemens"}, studio=None, nav_routes=[], pending_nav=[],
        budget=budget if budget is not None else [10_000], name_cache={}))
    return result


@pytest.mark.parametrize("raw", ["", "   ", "\n"])
def test_an_empty_reply_is_an_error_the_model_can_read(raw):
    assert _dispatch(raw) == EMPTY_RESULT
    assert "error" in json.loads(EMPTY_RESULT)


def test_a_real_result_passes_as_it_was():
    assert _dispatch('{"results": []}') == '{"results": []}'


def test_an_empty_reply_is_not_kept_as_a_file(monkeypatch):
    monkeypatch.setattr(calc_tools, "SANDBOX_URL", "http://sandbox")
    budget = tool_budget.new_turn_budget(10_000, python=True)
    assert "saved as" not in _dispatch("", budget)
    assert not budget.files.all()


def _search(fallback: httpx.Response) -> str:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search/results"):
            return httpx.Response(503, text="")
        return fallback

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await ToolRuntime(gmr_api_url="http://fake")._search_entities(
                client, {"query": "Siemens"})
    return asyncio.run(run())


def test_a_search_whose_fallback_fails_too_says_it_is_unavailable():
    out = json.loads(_search(httpx.Response(503, text="upstream connect error")))
    assert "unavailable" in out["error"] and "503" in out["error"]


def test_a_working_fallback_still_answers():
    assert _search(httpx.Response(200, text='{"results": [{"id": "a"}]}')) == '{"results": [{"id": "a"}]}'
