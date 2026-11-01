"""One query from the search bar: routed, answered, written down.

The answer is an ordinary assistant turn (src/assistant/service.py) with the
route's harness on it. What this adds around the turn:

* a record of the query (AskQueryModel), made before the turn so a turn that
  dies still leaves the question behind;
* the turn's stream, passed through to the page as it is, plus `ask_*` events
  the page draws from: the route, the verdicts, how many figures traced to
  the data, and the story;
* for a signed-in user whose answer made a chart, a draft data story: the
  answer as the story's text, its charts embedded where it placed them.

Events, in order: ask_route, then (for an answered route) ask_started, the
assistant's own events (status, chunk, thinking, tool_result, usage, error),
ask_verdicts (fact checks), ask_grounding, ask_story (when one was made), and
finally ask_done. The assistant's own `done` is dropped: the page is waiting
for ask_done, and the router closes the stream with one `done` of its own.
"""
from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from src.ask import grounding, harness, story_writer
from src.ask.repository import AskRepository
from src.ask.routing import ANSWERED, AskRouter, RouteDecision
from src.assistant import local_models, mock_llm
from src.assistant.service import AssistantService, ChatRequest
from src.assistant.tool_runtime import _sse as sse
from src.services.exceptions import NotFound
from src.services.report_service import ReportService

#: The model an answer runs on unless configured otherwise: the hosted
#: frontier model the assistant's real users have been answered by.
DEFAULT_ASK_MODEL = "minimax-m3"

_PLOT_TOOLS = ("mcp__gmr__studio_add_plot", "mcp__gmr__studio_update_plot")


def ask_model_for(preference: str | None, *, anonymous: bool) -> str:
    """Which model answers a query.

    The service's configuration decides, never the request: ASK_MODEL_ID for
    signed-in users, ASK_ANON_MODEL_ID for visitors (each defaulting to the
    other, then to MiniMax). One exception, for the e2e gate: a signed-in
    user who has chosen the scripted model gets it, as in the chat panel.
    """
    mock = mock_llm.MOCK_MODEL_ID
    if not anonymous and (preference or "").strip().lower() == mock and mock_llm.enabled():
        return mock
    names = ("ASK_ANON_MODEL_ID", "ASK_MODEL_ID") if anonymous else ("ASK_MODEL_ID",)
    wanted = next((os.environ[n] for n in names if os.environ.get(n)), DEFAULT_ASK_MODEL)
    if wanted == mock and not mock_llm.enabled():
        # Configured for the scripted model where it is not mounted: fail
        # closed, to the cheapest local model, never to a paid one.
        return local_models.anonymous_model_id()
    return wanted


@dataclass(frozen=True)
class AskRequest:
    query: str
    quote: str = ""
    source_url: str = ""
    user_id: str | None = None
    #: Resolved by the router exactly as for a chat turn.
    credential: tuple[str, str, str | None] | None = None
    model_preference: str | None = None


@dataclass
class _Turn:
    """What the page saw of the turn, kept for what comes after it."""
    answer_parts: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    verdicts: list[dict] = field(default_factory=list)
    gaps: list[dict] = field(default_factory=list)
    #: plot id -> its recipe, the latest the turn wrote.
    charts: dict[str, dict] = field(default_factory=dict)
    errored: bool = False

    @property
    def answer(self) -> str:
        return "".join(self.answer_parts)

    def take(self, event: str, data: dict) -> None:
        if event == "chunk":
            self.answer_parts.append(str(data.get("text") or ""))
        elif event == "error":
            self.errored = True
        elif event == "tool_result":
            self._tool_result(data)

    def _tool_result(self, data: dict) -> None:
        result = data.get("result") or ""
        self.sources.append(str(result))
        try:
            parsed = json.loads(result) if isinstance(result, str) else result
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and not parsed.get("error"):
            self._recorded(data.get("tool"), data.get("args") or {}, parsed)

    def _recorded(self, tool: str, args: dict, parsed: dict) -> None:
        """What a successful tool call adds to the answer's record."""
        if tool == harness.RECORD_VERDICTS:
            self.verdicts = [c for c in args.get("claims") or [] if isinstance(c, dict)]
        elif tool == harness.LOG_GAP:
            self.gaps.append({"missing": str(args.get("missing") or ""),
                              "dataset": str(args.get("dataset") or "")})
        elif tool in _PLOT_TOOLS and parsed.get("id"):
            recipe = story_writer.recipe_from_spec(parsed.get("name") or "", parsed.get("spec") or {})
            if recipe:
                self.charts[str(parsed["id"])] = recipe


@dataclass(frozen=True)
class _Answered:
    """What a story is written from."""
    query: str
    quote: str
    answer: str
    charts: list[dict]
    grounding: dict


def _parse(line: str) -> tuple[str, dict] | None:
    event, data = None, None
    for part in line.split("\n"):
        if part.startswith("event:"):
            event = part[len("event:"):].strip()
        elif part.startswith("data:"):
            try:
                data = json.loads(part[len("data:"):].strip())
            except ValueError:
                data = None
    if event is None:
        return None
    return event, data if isinstance(data, dict) else {}


def _footnote(report: dict) -> str:
    base = "Drafted by the Dargle assistant from Dargle's data."
    if report.get("checked"):
        return (f"{base} {report['traced']} of {report['checked']} figures traced to the "
                "data it retrieved.")
    return base


class AskService:
    def __init__(self, assistant: AssistantService, reports: ReportService,
                 repo: AskRepository, router: AskRouter) -> None:
        self._assistant = assistant
        self._reports = reports
        self._repo = repo
        self._router = router

    async def route(self, query: str, quote: str = "") -> RouteDecision:
        return await self._router.decide(query, quote)

    async def answer(self, req: AskRequest, decision: RouteDecision) -> AsyncIterator[str]:
        anonymous = req.user_id is None
        answered = decision.route in ANSWERED
        model_id = ask_model_for(req.model_preference, anonymous=anonymous) if answered else None
        row = await self._repo.create(
            user_id=req.user_id, query=req.query, quote=req.quote, source_url=req.source_url,
            route=decision.route.value, route_layer=decision.layer,
            route_confidence=decision.confidence,
            status="answering" if answered else "routed", model=model_id)
        conversation_key = f"ask:{row.id}" if answered and not anonymous else None
        row.conversation_key = conversation_key
        # Committed before the turn: a turn that dies still leaves its question.
        await self._repo.commit()
        yield sse("ask_route", {**decision.as_dict(), "ask_id": row.id})
        if not answered:
            yield sse("ask_done", {"ask_id": row.id, "answered": False})
            return
        yield sse("ask_started", {"ask_id": row.id, "conversation_key": conversation_key,
                                  "model": model_id, "anonymous": anonymous})

        turn = _Turn()
        chat = ChatRequest(
            user_id=req.user_id,
            # Signed-in answers are conversations the user can carry on in the
            # assistant panel; a visitor's turn is never stored, so its key is
            # only a label.
            conversation_key=conversation_key or "ask",
            message=harness.compose_message(req.query, req.quote, req.source_url),
            context_block="",
            has_editor=False,
            credential=req.credential,
            local_model_id=model_id,
            ask_route=decision.route.value,
        )
        async for line in self._assistant.turn(chat):
            parsed = _parse(line)
            if parsed is not None:
                if parsed[0] == "done":
                    continue
                turn.take(*parsed)
            yield line

        for event in await self._after_turn(req, row.id, turn):
            yield event

    async def _after_turn(self, req: AskRequest, ask_id: str, turn: _Turn) -> list[str]:
        """Check the figures, write the story, keep the record; the events
        that tell the page so."""
        answer = turn.answer
        report = grounding.check(answer, turn.sources).as_dict()
        charts = list(turn.charts.values())
        story_id = None
        if req.user_id and answer.strip() and charts:
            story_id = await self._write_story(req.user_id, _Answered(
                req.query, req.quote, answer, charts, report))
        await self._repo.finish(
            ask_id, status="answered" if answer.strip() else "failed", answer=answer,
            verdicts=turn.verdicts, gaps=turn.gaps, grounding=report, charts=charts,
            story_id=story_id)
        await self._repo.commit()
        events = [sse("ask_verdicts", {"claims": turn.verdicts})] if turn.verdicts else []
        events.append(sse("ask_grounding", report))
        if story_id:
            events.append(sse("ask_story", {"story_id": story_id, "path": f"/stories/{story_id}"}))
        events.append(sse("ask_done", {"ask_id": ask_id, "answered": bool(answer.strip()),
                                       "charts": charts, "gaps": turn.gaps}))
        return events

    async def _write_story(self, user_id: str, answered: "_Answered") -> str:
        title = (answered.query.strip() or "Is this correct?")[:200]
        story = await self._reports.create(user_id, title,
                                           story_writer.abstract_of(answered.answer) or None)
        document = story_writer.story_document(
            answered.query, answered.answer, answered.charts, quote=answered.quote,
            footnote=_footnote(answered.grounding))
        await self._reports.save_document(user_id, story.id, document, None,
                                          author_kind="assistant")
        return story.id

    async def story_for(self, ask_id: str, user_id: str) -> str:
        """The answer's story, written now if the turn did not write one."""
        row = await self._repo.get(ask_id)
        if row is None or row.user_id != user_id:
            raise NotFound("No such answer")
        if row.story_id:
            return row.story_id
        if not (row.answer or "").strip():
            raise NotFound("This query has no answer to write down")
        story_id = await self._write_story(user_id, _Answered(
            row.query, row.quote, row.answer, list(row.charts or []), dict(row.grounding or {})))
        row.story_id = story_id
        await self._repo.commit()
        return story_id

    async def get(self, ask_id: str, user_id: str) -> dict:
        row = await self._repo.get(ask_id)
        if row is None or row.user_id != user_id:
            raise NotFound("No such answer")
        return {"id": row.id, "query": row.query, "quote": row.quote,
                "source_url": row.source_url, "route": row.route, "status": row.status,
                "conversation_key": row.conversation_key, "answer": row.answer,
                "verdicts": row.verdicts, "gaps": row.gaps, "grounding": row.grounding,
                "charts": row.charts, "story_id": row.story_id,
                "created_at": row.created_at.isoformat() if row.created_at else None}
