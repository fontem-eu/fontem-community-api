"""Structured answers: a query from the search bar, routed, answered, kept.

An answered query becomes an answer (src/ask/answers.py): a page of its own at
/answers/<id>, written by the assistant and only by the assistant. Its first
revision answers the question; later ones answer it again with the feedback
of its owner or an administrator. What this module adds around the assistant
turn (src/assistant/service.py `answer_turn`):

* a record of every query (AskQueryModel), routed or answered, made before
  the turn so a turn that dies still leaves the question behind;
* for a visitor, the question check (src/ask/question_check.py) before any
  answer is written, since the answer is public the moment it exists;
* the answer and its revisions, with the figures checked against the data
  the turn retrieved and the charts the turn drew;
* the turn's stream, passed through as it is, plus ``ask_*`` events.

Events of an answer, in order: ask_route; then, for an answered route,
either ask_refused (the question check said no) or ask_answer (the answer's
id and address), ask_started, the assistant's own events (status, chunk,
thinking, tool_result, usage, error), ask_verdicts (a fact check's claims,
each with what the data shows; the name predates their losing verdicts),
ask_grounding, and finally ask_done. A revision streams the same, from
ask_answer on. The assistant's own ``done`` is dropped: the page waits for
ask_done, and the router closes the stream with one ``done`` of its own.
"""
from __future__ import annotations

import json
import logging
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from src.ask import answers as rules
from src.ask import grounding, harness, story_writer
from src.ask.answers import (
    PENDING, PRIVATE, PUBLIC, REMOVED, AnswerRepository, Viewer,
)
from src.ask.question_check import CheckUnavailable, QuestionCheck
from src.ask.repository import AskRepository
from src.ask.routing import ANSWERED, AskRouter, RouteDecision
from src.assistant import local_models, mock_llm
from src.assistant.audit_log import AuditLog, Interaction
from src.assistant.service import AssistantService, ChatRequest
from src.assistant.tool_runtime import _sse as sse
from src.assistant.turn_steps import SENT_BACK
from src.infra.postgres.models import AnswerModel, AnswerRevisionModel
from src.parliament_checks import FACT_CHECKER_ID
from src.services.exceptions import Conflict, NotFound, PermissionDenied

logger = logging.getLogger(__name__)

#: The model an answer runs on unless configured otherwise: the hosted
#: frontier model the assistant's real users have been answered by.
DEFAULT_ASK_MODEL = local_models.HOSTED_DEFAULT_ID

#: An answer still "answering" or "revising" after this long was left so by
#: a stream that died with its reader's page; it can be revised again.
STALE_AFTER = timedelta(minutes=15)

_NO_ANSWER = "No such answer"
_CHART_OPEN = "[[chart:"


def ask_model_for(preference: str | None, *, anonymous: bool) -> str:
    """Which model answers a query.

    The service's configuration decides, never the request: ASK_MODEL_ID for
    signed-in users, ASK_ANON_MODEL_ID for visitors (each defaulting to the
    other, then to DeepSeek). One exception, for the e2e gate: a signed-in
    user who has chosen the scripted model gets it, as in the chat panel.
    """
    mock = mock_llm.MOCK_MODEL_ID
    if not anonymous and (preference or "").strip().lower() == mock and mock_llm.enabled():
        return mock
    names = ("ASK_ANON_MODEL_ID", "ASK_MODEL_ID") if anonymous else ("ASK_MODEL_ID",)
    wanted = next((os.environ[n] for n in names if os.environ.get(n)), DEFAULT_ASK_MODEL)
    if wanted == mock and not mock_llm.enabled():
        # Configured for the scripted model where it is not mounted. There is no
        # free model to fall back to since the local one left (2026-11-17), so
        # this is the default; what a visitor's answers cost stays bounded by
        # their allowance, and a person's by their daily cap.
        return DEFAULT_ASK_MODEL
    return wanted


class Refused(Exception):
    """The question check said no: what to tell the person who asked."""

    def __init__(self, reason: str, categories: list[str] | None = None) -> None:
        self.reason = reason or "This can't be published on Dargle."
        self.categories = list(categories or [])
        super().__init__(self.reason)


# What one question arrives with: a dataclass of fields, not a design to split.
@dataclass(frozen=True)
class AskRequest:  # pylint: disable=too-many-instance-attributes
    query: str
    quote: str = ""
    source_url: str = ""
    user_id: str | None = None
    #: A visitor's key, hashed: what makes the answer theirs.
    visitor: str | None = None
    #: The language to answer in: the one the user has the platform in.
    locale: str | None = None
    #: Resolved by the router exactly as for a chat turn.
    credential: tuple[str, str, str | None] | None = None
    model_preference: str | None = None
    #: Where the text was said (the debate's subject, the passage around it),
    #: for the model to understand the text; the Parliament fact checks give it.
    context: str = ""
    #: The model is not told the source (the page still shows it): a source
    #: says where, and from where who; the check is of the words alone.
    blind: bool = False
    #: When the text was said (ISO date): what the check is as of.
    said_on: str = ""


@dataclass(frozen=True)
class AskStores:
    """Where answered queries are kept: the query log and the answers."""
    queries: AskRepository
    answers: AnswerRepository


@dataclass(frozen=True)
class _Provenance:
    """Who asked for a revision, how, and what wrote it."""
    instruction: str
    requested_by: str | None
    requested_as: str
    model: str | None


@dataclass(frozen=True)
class RevisionRequest:
    feedback: str
    viewer: Viewer
    credential: tuple[str, str, str | None] | None = None
    model_preference: str | None = None
    locale: str | None = None


@dataclass
class _Turn:
    """What the page saw of the turn, kept for what comes after it."""
    #: The text since the last look-up, in stretches cut by the answer's own
    #: tools: a model can write its answer, then log a gap, then sign off ("The
    #: gap is logged."), and the answer is not the sign-off.
    stretches: list[list[str]] = field(default_factory=lambda: [[]])
    sources: list[str] = field(default_factory=list)
    verdicts: list[dict] = field(default_factory=list)
    gaps: list[dict] = field(default_factory=list)
    #: chart id -> {id, name, spec}, as ask_add_chart returned it.
    charts: dict[str, dict] = field(default_factory=dict)

    @property
    def answer(self) -> str:
        """The last stretch that is long enough to be an answer, so a corrected
        answer beats a longer first go; failing that, the longest."""
        texts = ["".join(stretch) for stretch in self.stretches]
        whole = [t for t in texts if len(t.strip()) >= harness.LEAST_ANSWER]
        return whole[-1] if whole else max(texts, key=len)

    def take(self, event: str, data: dict) -> None:
        if event == "chunk":
            self.stretches[-1].append(str(data.get("text") or ""))
        elif event == "status" and data.get("phase") in ("tool_use", "spent", SENT_BACK):
            self._status(data)
        elif event == "tool_result":
            self._tool_result(data)

    def _status(self, data: dict) -> None:
        if data.get("phase") == SENT_BACK or (
                data.get("phase") == "tool_use" and data.get("tool") in harness.ASK_TOOLS):
            self.stretches.append([])
            return
        # Words before a look-up are the model working, not the answer, and a
        # turn that ran out of steps has no answer to keep.
        self.stretches = [[]]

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
        if tool == harness.RECORD_CLAIMS:
            # The claim, a verdict from the known set and what the data shows,
            # nothing else a model sent (harness.CLAIM_FIELDS).
            self.verdicts = harness.recorded_claims(args)
            # A new fact check says what is missing in the same call.
            if str(args.get("missing") or "").strip():
                self.gaps.append({"missing": str(args["missing"]),
                                  "dataset": str(args.get("dataset") or "")})
        elif tool == harness.LOG_GAP:
            self.gaps.append({"missing": str(args.get("missing") or ""),
                              "dataset": str(args.get("dataset") or "")})
        elif tool == harness.ADD_CHART and parsed.get("id"):
            self.charts[str(parsed["id"])] = {
                "id": str(parsed["id"]), "name": str(parsed.get("name") or ""),
                "spec": parsed.get("spec") or {}}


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


def placed_charts(body: str) -> list[str]:
    """The chart names the text places, in order: lines `[[chart: name]]`."""
    names = []
    for line in body.splitlines():
        text = line.strip()
        if text.startswith(_CHART_OPEN) and text.endswith("]]"):
            name = text[len(_CHART_OPEN):-2].strip()
            if name and name not in names:
                names.append(name)
    return names


def named_markers(body: str, charts: list[dict]) -> str:
    """The text with each chart placed by its name: a model given a chart's id
    back sometimes places it by that, and a name is what the page looks up."""
    for chart in charts:
        if chart.get("id") and chart.get("name"):
            body = body.replace(f"{_CHART_OPEN} {chart['id']}]]", f"{_CHART_OPEN} {chart['name']}]]")
            body = body.replace(f"{_CHART_OPEN}{chart['id']}]]", f"{_CHART_OPEN} {chart['name']}]]")
    return body


def without_lost_charts(body: str, charts: list[dict]) -> str:
    """The text without markers for charts it does not have: a chart that failed
    its checks would otherwise hold its place on the page for good."""
    kept = {c.get("name") for c in charts}
    lines = [line for line in body.splitlines()
             if not placed_charts(line) or placed_charts(line)[0] in kept]
    return "\n".join(lines)


def charts_for(body: str, made: list[dict], earlier: list[dict]) -> list[dict]:
    """The charts a revision keeps: every one this turn made, and each
    earlier one the text still places. One chart to a name: a new chart wins over
    an earlier one, and the later of two new ones, since a model that redoes a chart
    adds it again."""
    latest = {c["name"]: c for c in made}
    placed = set(placed_charts(body))
    return list(latest.values()) + [c for c in earlier
                                    if c.get("name") in placed and c["name"] not in latest]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _answer_event(answer: AnswerModel) -> dict:
    return {"answer_id": answer.id, "path": f"/answers/{answer.id}",
            "visibility": answer.visibility, "anonymous": answer.owner_id is None,
            "revision": answer.revision}


class AskService:
    # The audit log is optional like the check: tests that are not about it leave it out.
    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def __init__(self, assistant: AssistantService, stores: AskStores, router: AskRouter,
                 check: QuestionCheck | None = None, audit: AuditLog | None = None) -> None:
        self._assistant = assistant
        self._queries = stores.queries
        self._answers = stores.answers
        self._router = router
        self._check = check or QuestionCheck.from_env()
        self._audit = audit

    async def route(self, query: str, quote: str = "") -> RouteDecision:
        return await self._router.decide(query, quote)

    # ── answering ─────────────────────────────────────────────

    async def answer(self, req: AskRequest, decision: RouteDecision) -> AsyncIterator[str]:
        """A question answered, streamed, with the administrators' record of it
        (src/assistant/audit_log.py): routed to search, refused by the check, or
        answered, whoever asked."""
        stream = self._answer(req, decision)
        if self._audit is None:
            async for line in stream:
                yield line
            return
        details = {k: v for k, v in (("quote", req.quote), ("source_url", req.source_url)) if v}
        interaction = Interaction(surface="ask", user_id=req.user_id, question=req.query,
                                  locale=req.locale, details=details,
                                  own_key=bool(req.credential))
        async for line in self._audit.recorded(interaction, stream):
            yield line

    async def _answer(self, req: AskRequest, decision: RouteDecision) -> AsyncIterator[str]:
        anonymous = req.user_id is None
        answered = decision.route in ANSWERED
        model_id = ask_model_for(req.model_preference, anonymous=anonymous) if answered else None
        log = await self._queries.create(
            user_id=req.user_id, query=req.query, quote=req.quote, source_url=req.source_url,
            route=decision.route.value, route_layer=decision.layer,
            route_confidence=decision.confidence,
            status="answering" if answered else "routed", model=model_id)
        # Committed before anything else: a turn that dies still leaves its question.
        await self._queries.commit()
        yield sse("ask_route", {**decision.as_dict(), "ask_id": log.id})
        if not answered:
            yield sse("ask_done", {"ask_id": log.id, "answered": False})
            return

        # A visitor's question is read first: it runs a model on our account.
        verdict, refusal = await self._screen(req, log.id) if anonymous else (None, [])
        for event in refusal:
            yield event
        if refusal:
            return
        answer = await self._answers.create(
            owner_id=req.user_id, visitor_key_hash=None if req.user_id else req.visitor,
            question=req.query, quote=req.quote,
            source_url=req.source_url, route=decision.route.value,
            visibility=PRIVATE,
            status="answering", check_verdict=verdict.verdict if verdict else None,
            check_reason=verdict.reason if verdict else "",
            check_categories=verdict.categories if verdict else [])
        log.answer_id = answer.id
        await self._answers.commit()
        async for line in self._first_revision(req, answer, log.id, model_id):
            yield line

    async def _first_revision(self, req: AskRequest, answer: AnswerModel, ask_id: str,
                              model_id: str | None) -> AsyncIterator[str]:
        """The turn that writes revision 1, streamed, then kept."""
        yield sse("ask_answer", _answer_event(answer))
        yield sse("ask_started", {"ask_id": ask_id, "answer_id": answer.id, "model": model_id,
                                  "anonymous": req.user_id is None})
        turn = _Turn()
        chat = ChatRequest(
            user_id=req.user_id, conversation_key=f"answer:{answer.id}",
            message=harness.compose_message(
                req.query, req.quote, "" if req.blind else req.source_url, req.context,
                req.said_on),
            context_block="", has_editor=False, credential=req.credential,
            local_model_id=model_id, ask_route=answer.route, locale=req.locale)
        async for line in self._stream(chat, turn):
            yield line
        rev = await self._keep(answer, turn, _Provenance("", req.user_id, "asker", model_id))
        await self._queries.finish(ask_id, status="answered" if rev else "failed",
                                   answer=rev.body_md if rev else "")
        await self._answers.commit()
        for event in self._closing(answer, turn, rev):
            yield event

    async def _screen(self, req: AskRequest, ask_id: str):
        """The question check for a visitor's question: (verdict, []) to go
        on, or (None, the events that refuse it). The answer starts private, so
        a question the check would hold still gets one, and so does any question
        while the check is down: the check that protects the public runs when
        someone publishes."""
        try:
            verdict = await self._check.check(req.query, req.quote)
        except CheckUnavailable as exc:
            logger.warning("ask: question check unavailable: %s", exc)
            return None, []
        if verdict.verdict == "block":
            await self._queries.finish(ask_id, status="refused")
            await self._queries.commit()
            return None, [
                sse("ask_refused", {"reason": "check", "message": verdict.reason,
                                    "categories": verdict.categories}),
                sse("ask_done", {"ask_id": ask_id, "answered": False, "refused": True})]
        return verdict, []

    async def _stream(self, chat: ChatRequest, turn: _Turn) -> AsyncIterator[str]:
        async for line in self._assistant.answer_turn(chat):
            parsed = _parse(line)
            if parsed is not None:
                if parsed[0] == "done":
                    continue
                turn.take(*parsed)
            yield line

    async def _keep(self, answer: AnswerModel, turn: _Turn, provenance: _Provenance,
                    current: harness.CurrentAnswer | None = None,
                    ) -> AnswerRevisionModel | None:
        """Write the turn down as the answer's next revision, on top of `current`
        if there is one. None when the turn wrote nothing: the answer keeps the
        revision it had."""
        current = current or harness.CurrentAnswer(answer.question, answer.quote or "")
        body = named_markers(turn.answer.strip(), list(turn.charts.values()))
        if not body:
            answer.status = "ready" if answer.revision else "failed"
            await self._answers.touch(answer)
            return None
        charts = charts_for(body, list(turn.charts.values()), current.charts)
        body = without_lost_charts(body, charts)
        rev = await self._answers.add_revision(
            answer, body_md=body,
            charts=charts,
            # A turn that ran out of steps before recording them doesn't lose them,
            # and an old answer's verdict labels are not carried into the new one.
            verdicts=turn.verdicts or harness.recorded_claims({"claims": current.verdicts}),
            gaps=turn.gaps,
            # What the reader said is no untraced figure: "90%" in an answer about
            # a claim of 90% came from whoever asked. Nor is what the version
            # before it had already traced.
            grounding=grounding.check(
                body, [*turn.sources, answer.question, answer.quote or "",
                       *current.requests, provenance.instruction,
                       current.known_figures]).as_dict(),
            instruction=provenance.instruction, requested_by=provenance.requested_by,
            requested_as=provenance.requested_as, model=provenance.model)
        answer.summary = story_writer.abstract_of(body)
        answer.status = "ready"
        if answer.visibility == PUBLIC and answer.published_at is None:
            answer.published_at = _now()
        return rev

    @staticmethod
    def _closing(answer: AnswerModel, turn: _Turn, rev: AnswerRevisionModel | None) -> list[str]:
        verdicts = harness.recorded_claims(
            {"claims": rev.verdicts if rev is not None else turn.verdicts})
        events = [sse("ask_verdicts", {"claims": verdicts})] if verdicts else []
        if rev is not None:
            events.append(sse("ask_grounding", rev.grounding))
        events.append(sse("ask_done", {
            **_answer_event(answer), "answered": rev is not None,
            "charts": rev.charts if rev is not None else [], "gaps": turn.gaps,
            # What was kept, which is what the page should end up showing.
            "body": rev.body_md if rev is not None else ""}))
        return events

    # ── revising ──────────────────────────────────────────────

    async def start_revision(self, answer_id: str, req: RevisionRequest) -> AnswerModel:
        """Everything that can refuse a revision, before its stream starts.

        Raises NotFound, PermissionDenied, Conflict (being written, or no
        text yet), Refused (the feedback on a public answer did not pass the
        check) or CheckUnavailable.
        """
        viewer = req.viewer
        answer = await self._visible(answer_id, viewer)
        if not rules.permissions(answer, viewer)["revise"]:
            raise PermissionDenied("Only its owner or an administrator can ask for a new version.",
                                   code="answer_owner_only")
        if self._busy(answer):
            raise Conflict("This answer is being written. Try again when it is done.", code="answer_being_written")
        if answer.revision == 0:
            raise Conflict("This answer has no text yet to revise.", code="answer_no_text")
        if not viewer.admin and answer.visibility in (PUBLIC, PENDING):
            # The new version will be public too: the feedback is read first.
            verdict = await self._check.check(answer.question, feedback=req.feedback)
            if verdict.verdict != "ok":
                raise Refused(verdict.reason, verdict.categories)
        answer.status = "revising"
        await self._answers.touch(answer)
        await self._answers.commit()
        return answer

    async def revise(self, answer: AnswerModel, req: RevisionRequest) -> AsyncIterator[str]:
        """The new version, streamed, and recorded like a question. Call
        start_revision first."""
        stream = self._revise(answer, req)
        if self._audit is None:
            async for line in stream:
                yield line
            return
        viewer = req.viewer
        interaction = Interaction(
            surface="ask_revision", user_id=viewer.user_id, question=req.feedback,
            locale=req.locale, answer_id=answer.id, conversation_key=f"answer:{answer.id}",
            details={"requested_as": "owner" if viewer.owns(answer) else "admin",
                     "question": answer.question},
            own_key=bool(req.credential))
        async for line in self._audit.recorded(interaction, stream):
            yield line

    async def _revise(self, answer: AnswerModel, req: RevisionRequest) -> AsyncIterator[str]:
        viewer = req.viewer
        current = await self._current_answer(answer)
        model_id = ask_model_for(req.model_preference, anonymous=viewer.user_id is None)
        yield sse("ask_answer", _answer_event(answer))
        yield sse("ask_started", {"answer_id": answer.id, "model": model_id, "revising": True})
        turn = _Turn()
        chat = ChatRequest(
            user_id=viewer.user_id, conversation_key=f"answer:{answer.id}",
            message=harness.compose_revision_message(current, req.feedback),
            context_block="", has_editor=False, credential=req.credential,
            local_model_id=model_id, ask_route=answer.route, ask_revising=True,
            ask_known_figures=current.known_figures, locale=req.locale)
        async for line in self._stream(chat, turn):
            yield line
        rev = await self._keep(answer, turn, _Provenance(
            req.feedback, viewer.user_id, "owner" if viewer.owns(answer) else "admin", model_id),
            current)
        await self._answers.commit()
        for event in self._closing(answer, turn, rev):
            yield event

    async def _current_answer(self, answer: AnswerModel) -> harness.CurrentAnswer:
        """The thread so far: every request made of this answer, in order, and the
        version they led to."""
        history = await self._answers.revisions(answer.id)
        latest = next((r for r in reversed(history) if r.n == answer.revision), None)
        return harness.CurrentAnswer(
            question=answer.question, quote=answer.quote or "",
            body=latest.body_md if latest else "",
            charts=list(latest.charts or []) if latest else [],
            verdicts=list(latest.verdicts or []) if latest else [],
            gaps=list(latest.gaps or []) if latest else [],
            requests=[r.instruction for r in history if r.instruction],
            untraced=list((latest.grounding or {}).get("untraced") or []) if latest else [])

    @staticmethod
    def _busy(answer: AnswerModel) -> bool:
        if answer.status not in ("answering", "revising"):
            return False
        updated = answer.updated_at or answer.created_at
        if updated is not None and updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        return updated is None or _now() - updated < STALE_AFTER

    # ── publishing and moderating ─────────────────────────────

    async def publish(self, answer_id: str, viewer: Viewer) -> dict:
        """The owner makes an answer public, once its question passes the
        check. A question the check holds goes to an administrator."""
        answer = await self._visible(answer_id, viewer)
        if not rules.permissions(answer, viewer)["publish"]:
            raise PermissionDenied("Only its owner can publish a private answer.", code="answer_owner_only")
        if answer.revision == 0:
            raise Conflict("This answer has no text yet to publish.", code="answer_no_text")
        verdict = await self._check.check(answer.question, answer.quote)
        answer.check_verdict = verdict.verdict
        answer.check_reason = verdict.reason
        answer.check_categories = verdict.categories
        if verdict.verdict == "block":
            await self._answers.touch(answer)
            await self._answers.commit()
            raise Refused(verdict.reason, verdict.categories)
        answer.visibility = PUBLIC if verdict.verdict == "ok" else PENDING
        if answer.visibility == PUBLIC:
            answer.published_at = _now()
        await self._answers.touch(answer)
        await self._answers.commit()
        return await self.get(answer_id, viewer)

    async def unpublish(self, answer_id: str, viewer: Viewer) -> dict:
        answer = await self._visible(answer_id, viewer)
        if not rules.permissions(answer, viewer)["unpublish"]:
            raise PermissionDenied("Only its owner can make an answer private again.", code="answer_owner_only")
        answer.visibility = PRIVATE
        answer.published_at = None
        await self._answers.touch(answer)
        await self._answers.commit()
        return await self.get(answer_id, viewer)

    async def remove(self, answer_id: str, viewer: Viewer, reason: str) -> dict:
        """An administrator takes an answer out of public view."""
        answer = await self._visible(answer_id, viewer)
        if not rules.permissions(answer, viewer)["remove"]:
            raise PermissionDenied("Only an administrator can remove an answer.", code="trust_level_admin")
        answer.visibility = REMOVED
        answer.removed_reason = reason.strip()
        answer.removed_by = viewer.user_id
        await self._answers.touch(answer)
        await self._answers.commit()
        return await self.get(answer_id, viewer)

    async def restore(self, answer_id: str, viewer: Viewer) -> dict:
        """An administrator makes a held or removed answer public."""
        answer = await self._visible(answer_id, viewer)
        if not rules.permissions(answer, viewer)["restore"]:
            raise PermissionDenied("Only an administrator can publish a held or removed answer.",
                                   code="trust_level_admin")
        answer.visibility = PUBLIC
        answer.removed_reason = ""
        answer.removed_by = None
        answer.published_at = answer.published_at or _now()
        await self._answers.touch(answer)
        await self._answers.commit()
        return await self.get(answer_id, viewer)

    async def delete(self, answer_id: str, viewer: Viewer) -> None:
        answer = await self._visible(answer_id, viewer)
        if not rules.permissions(answer, viewer)["delete"]:
            raise PermissionDenied("Only its owner or an administrator can delete an answer.", code="answer_owner_only")
        await self._answers.delete(answer.id)
        await self._answers.commit()

    # ── reading ───────────────────────────────────────────────

    async def _visible(self, answer_id: str, viewer: Viewer) -> AnswerModel:
        """The answer, or NotFound — also for one this viewer may not see, so
        a private answer's address does not even confirm that it exists."""
        answer = await self._answers.get(answer_id)
        if answer is None or not rules.can_view(answer, viewer):
            raise NotFound(_NO_ANSWER)
        return answer

    async def get(self, answer_id: str, viewer: Viewer, revision: int | None = None) -> dict:
        answer = await self._visible(answer_id, viewer)
        history = await self._answers.revisions(answer.id)
        wanted = revision if revision is not None else answer.revision
        current = next((r for r in history if r.n == wanted), None)
        if revision is not None and current is None:
            raise NotFound("No such revision")
        view = rules.full_view(answer, viewer, current, history)
        view["shown_revision"] = current.n if current is not None else 0
        return view

    async def mine(self, viewer: Viewer, limit: int = 50,
                   before: datetime | None = None) -> list[dict]:
        """The viewer's answers: their account's, or those of the key they hold."""
        if viewer.user_id:
            rows = await self._answers.owned(viewer.user_id, limit, before)
        elif viewer.visitor:
            rows = await self._answers.of_visitor(viewer.visitor, limit, before)
        else:
            rows = []
        return [rules.summary_view(a) for a in rows]

    async def claim(self, viewer: Viewer) -> int:
        """A visitor signed in: what they asked becomes their account's."""
        if not viewer.user_id or not viewer.visitor:
            return 0
        claimed = await self._answers.claim(viewer.visitor, viewer.user_id)
        await self._answers.commit()
        return claimed

    async def anonymous(self, viewer: Viewer, limit: int = 50,
                        before: datetime | None = None) -> list[dict]:
        """What visitors have asked, for an administrator."""
        if not viewer.admin:
            raise PermissionDenied("Only an administrator can browse visitors' answers.", code="trust_level_admin")
        return [rules.summary_view(a) for a in await self._answers.anonymous(limit, before)]

    async def public(self, limit: int = 50, before: datetime | None = None) -> list[dict]:
        """The public answers people asked for, newest first. The Parliament
        fact checks' are found from the debates they check, not listed here:
        hundreds a sitting day would bury everyone else's."""
        return [rules.summary_view(a)
                for a in await self._answers.with_visibility(
                    PUBLIC, limit, before, exclude_owner=FACT_CHECKER_ID)]

    async def held(self, viewer: Viewer, limit: int = 50) -> list[dict]:
        """Answers waiting for an administrator: published, and held by the check."""
        if not viewer.admin:
            raise PermissionDenied("Only an administrator can see held answers.", code="trust_level_admin")
        return [rules.summary_view(a)
                for a in await self._answers.with_visibility(PENDING, limit)]
