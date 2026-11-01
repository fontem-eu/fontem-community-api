"""One query from the search bar, routed, answered and written down."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from src.ask import harness
from src.ask.routing import AskRouter, Route, RouteDecision
from src.ask.service import AskRequest, AskService, ask_model_for
from src.assistant import local_models, mock_llm
from src.assistant.tool_runtime import _sse as sse
from src.services.exceptions import NotFound
from tests.ask_fakes import InMemoryAskRepository

PLOT = {"id": "plot-1", "name": "Contracts by year",
        "spec": {"sources": [{"name": "s1", "lang": "cypher", "query": "RETURN 1 AS v"}],
                 "chart": "bar_h", "x": "year", "y": "v"}}


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def collect(gen):
    async def drain():
        return [line async for line in gen]
    return run(drain())


def events(lines):
    out = []
    for line in lines:
        name = next((p[6:].strip() for p in line.split("\n") if p.startswith("event:")), None)
        data = next((p[5:].strip() for p in line.split("\n") if p.startswith("data:")), "{}")
        out.append((name, json.loads(data)))
    return out


class FakeAssistant:
    def __init__(self, lines):
        self.lines = lines
        self.requests = []

    async def turn(self, req):
        self.requests.append(req)
        for line in self.lines:
            yield line


class FakeReports:
    def __init__(self):
        self.created, self.saved = [], []

    async def create(self, user_id, title, abstract=None):
        self.created.append((user_id, title, abstract))
        return SimpleNamespace(id=f"story-{len(self.created)}")

    async def save_document(self, user_id, report_id, content, _base_revision=None, *,
                            author_kind="human"):
        self.saved.append((user_id, report_id, content, author_kind))


def tool_result(tool, args, result):
    return sse("tool_result", {"call_id": "c", "tool": tool, "args": args,
                               "result": json.dumps(result)})


RESEARCH_TURN = [
    sse("status", {"phase": "tool_use", "tool": "mcp__gmr__query_graph"}),
    tool_result("mcp__gmr__query_graph", {}, {"rows": [{"contracts": 1234}]}),
    tool_result("mcp__gmr__studio_add_plot", {"project_id": "p"}, PLOT),
    tool_result(harness.LOG_GAP, {"missing": "plant progress"}, {"logged": True}),
    sse("chunk", {"text": "There were **1,234** contracts.\n\n"}),
    sse("chunk", {"text": "[[chart: Contracts by year]]\n"}),
    sse("done", {}),
]

RESEARCH = RouteDecision(Route.RESEARCH, 0.2, "examples", "test")


def service(lines, repo=None):
    assistant, reports = FakeAssistant(lines), FakeReports()
    repo = repo or InMemoryAskRepository()
    return AskService(assistant, reports, repo, AskRouter(None, None)), assistant, reports, repo


class TestAnswer:
    def test_a_signed_in_answer_with_a_chart_becomes_a_story(self):
        svc, assistant, reports, repo = service(RESEARCH_TURN)
        lines = collect(svc.answer(AskRequest("How many contracts?", user_id="u1"), RESEARCH))
        names = [n for n, _ in events(lines)]
        assert names[:2] == ["ask_route", "ask_started"]
        assert names[-3:] == ["ask_grounding", "ask_story", "ask_done"]
        assert "done" not in names  # the assistant's own; the router closes the stream

        req = assistant.requests[0]
        assert req.ask_route == "research"
        assert req.conversation_key.startswith("ask:")
        assert not req.has_editor

        (user, story_id, content, author) = reports.saved[0]
        assert (user, author) == ("u1", "assistant")
        blocks = content["tiptap"]["content"]
        assert any(b["type"] == "widget" and b["attrs"]["title"] == "Contracts by year"
                   for b in blocks)
        row = next(iter(repo.rows.values()))
        assert (row.status, row.story_id) == ("answered", story_id)
        assert row.gaps == [{"missing": "plant progress", "dataset": ""}]
        assert row.grounding == {"checked": 1, "traced": 1, "untraced": []}

    def test_a_visitor_gets_the_answer_and_no_story(self):
        svc, assistant, reports, repo = service(RESEARCH_TURN)
        names = [n for n, _ in events(collect(svc.answer(AskRequest("How many?"), RESEARCH)))]
        assert "ask_story" not in names
        assert not reports.created
        assert assistant.requests[0].user_id is None
        assert next(iter(repo.rows.values())).user_id is None

    def test_a_fact_check_reports_its_verdicts(self):
        claims = [{"claim": "X", "verdict": "cant_check", "summary": "no data"}]
        lines = [tool_result(harness.RECORD_VERDICTS, {"claims": claims}, {"recorded": 1}),
                 sse("chunk", {"text": "Can't check."})]
        svc, *_ = service(lines)
        decision = RouteDecision(Route.FACT_CHECK, 0.9, "rules", "t")
        got = dict(events(collect(svc.answer(AskRequest("Is this correct?", quote="X"),
                                             decision))))
        assert got["ask_verdicts"] == {"claims": claims}

    def test_a_lookup_runs_no_turn(self):
        svc, assistant, _, repo = service(RESEARCH_TURN)
        decision = RouteDecision(Route.LOOKUP, 0.95, "rules", "a short name")
        names = [n for n, _ in events(collect(svc.answer(AskRequest("Siemens AG"), decision)))]
        assert names == ["ask_route", "ask_done"]
        assert not assistant.requests
        assert next(iter(repo.rows.values())).status == "routed"

    def test_a_failed_verdict_record_is_not_a_verdict(self):
        lines = [tool_result(harness.RECORD_VERDICTS, {"claims": []},
                             {"error": "claims must be a non-empty list"})]
        svc, *_ = service(lines)
        names = [n for n, _ in events(collect(svc.answer(AskRequest("q?"), RESEARCH)))]
        assert "ask_verdicts" not in names


class TestStoryLater:
    def test_an_answer_without_a_chart_can_be_written_down_on_request(self):
        lines = [sse("chunk", {"text": "Plain answer."})]
        svc, _, reports, repo = service(lines)
        collect(svc.answer(AskRequest("q?", user_id="u1"), RESEARCH))
        ask_id = next(iter(repo.rows))
        story_id = run(svc.story_for(ask_id, "u1"))
        assert reports.created and story_id == "story-1"
        assert run(svc.story_for(ask_id, "u1")) == story_id  # once

    def test_someone_elses_answer_is_not_found(self):
        svc, _, _, repo = service([sse("chunk", {"text": "a"})])
        collect(svc.answer(AskRequest("q?", user_id="u1"), RESEARCH))
        with pytest.raises(NotFound):
            run(svc.story_for(next(iter(repo.rows)), "u2"))


class TestModel:
    def test_configuration_names_the_model(self, monkeypatch):
        monkeypatch.delenv("ASK_MODEL_ID", raising=False)
        monkeypatch.delenv("ASK_ANON_MODEL_ID", raising=False)
        assert ask_model_for("qwen3-1.7b", anonymous=False) == "minimax-m3"
        monkeypatch.setenv("ASK_MODEL_ID", "glm-5.1")
        assert ask_model_for(None, anonymous=True) == "glm-5.1"
        monkeypatch.setenv("ASK_ANON_MODEL_ID", "qwen3-30b")
        assert ask_model_for(None, anonymous=True) == "qwen3-30b"

    def test_the_scripted_model_only_where_the_mock_is_on(self, monkeypatch):
        monkeypatch.delenv("ASK_MODEL_ID", raising=False)
        monkeypatch.setenv("ASSIST_MOCK_MODEL", "1")
        assert ask_model_for(mock_llm.MOCK_MODEL_ID, anonymous=False) == mock_llm.MOCK_MODEL_ID
        # A visitor cannot pick it: their preference is never read.
        assert ask_model_for(mock_llm.MOCK_MODEL_ID, anonymous=True) == "minimax-m3"
        monkeypatch.setenv("ASSIST_MOCK_MODEL", "")
        monkeypatch.setenv("ASK_ANON_MODEL_ID", mock_llm.MOCK_MODEL_ID)
        # Misconfigured: fails closed to the free local model, not a paid one.
        assert ask_model_for(None, anonymous=True) == local_models.anonymous_model_id()
