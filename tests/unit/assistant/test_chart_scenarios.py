"""The scripted chart scenarios, run through the real tool runtime.

Charts were lost or misplaced twice: on 2026-09-02 (four plot cards accepted,
one chart saved) and on 2026-11-19 (a body with five placeholders, then five
charts: one survived). The e2e gate now runs two scripts that rebuild those
turns against the deployed services (fontem-smoke-tests ASSIST-CHARTS and
ASSIST-CHART-CARDS). This runs the same scripts here, through the same
dispatch and with the real ReportService and Studio, so a script that cannot
finish is caught before it reaches a gate.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import asyncio
import json

import pytest

from src.assistant import doc_edit, mock_llm
from src.assistant.doc_ops import DocOps
from src.assistant.studio_ops import StudioOps
from src.assistant.tool_runtime import ToolRuntime
from tests.conftest import seed_user


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture
def world(services):
    owner = _run(seed_user(services["user_repo"], "author")).id
    return services["report_svc"], StudioOps(services["data_project_svc"], owner), owner


def _play(prompt: str, doc, studio) -> tuple[str, list[str]]:
    """Run a scenario to its answer. Returns the answer and the tools called."""
    messages: list[dict] = [{"role": "user", "content": prompt}]
    called: list[str] = []
    runtime = ToolRuntime(gmr_api_url="http://fontem-api")
    for _ in range(20):
        step = mock_llm.next_step(messages)
        if "text" in step:
            return step["text"], called
        batch = step.get("tools") or [step]
        ids = [f"c{len(messages)}-{i}" for i in range(len(batch))]
        messages.append({"role": "assistant", "content": None, "tool_calls": [
            {"id": i, "type": "function", "function": {"name": t["tool"]}}
            for i, t in zip(ids, batch)]})
        for call_id, t in zip(ids, batch):
            out, _ = _run(runtime.dispatch(
                None, t["tool"], t.get("args") or {}, studio=studio, nav_routes=[],
                pending_nav=[], budget=[200_000], name_cache={}, traced=[], doc=doc))
            called.append(t["tool"])
            messages.append({"role": "tool", "tool_call_id": call_id,
                             "name": t["tool"], "content": out})
    raise AssertionError("the scenario never answered")


def test_charts_land_at_their_placeholders_in_a_story_written_by_id(world):
    reports, studio, owner = world
    answer, called = _play("E2E-SCENARIO: charts MOCK-CHARTS-1", DocOps(reports, owner, None), studio)
    assert answer.startswith("MOCK-OK"), answer
    # The three plots are made together, and inserted together, in reverse.
    assert called.count("mcp__gmr__studio_add_plot") == 3
    assert called.count("mcp__gmr__insert_studio_plot") == 3
    story = answer.split("story ")[1].split(",")[0]
    head = _run(reports.draft_head(owner, story))
    assert doc_edit.body_text(head.content_json) == mock_llm.CHARTS_PLACED
    assert doc_edit.placeholders(head.content_json) == []


def test_the_open_story_gets_the_body_and_its_charts_as_cards(world):
    reports, studio, owner = world
    story = _run(reports.create(owner, title="Open in the editor")).id
    answer, called = _play("E2E-SCENARIO: chart-cards MOCK-CARDS-1",
                           DocOps(reports, owner, story), studio)
    assert answer == "MOCK-OK: proposed the body and 3 charts, project " + \
        answer.rsplit("project ", 1)[1], answer
    assert called[-4:] == ["mcp__gmr__replace_body"] + ["mcp__gmr__insert_studio_plot"] * 3
    # Cards only: the story is untouched until the user applies them.
    assert _run(reports.draft_head(owner, story)) is None


def test_a_batch_of_tool_calls_streams_as_one_response():
    step = {"tools": [{"tool": "a", "args": {"x": 1}}, {"tool": "b", "args": {}}]}
    chunks = mock_llm.stream_chunks(step, "mock-e2e")
    calls = json.loads(chunks[0].split("data: ", 1)[1])["choices"][0]["delta"]["tool_calls"]
    assert [(c["index"], c["function"]["name"]) for c in calls] == [(0, "a"), (1, "b")]
    whole = mock_llm.completion(step, "mock-e2e")["choices"][0]["message"]["tool_calls"]
    assert [c["function"]["name"] for c in whole] == ["a", "b"]
