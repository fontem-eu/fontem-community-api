"""Structured answers: a query routed, answered, kept, revised, published."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from src.ask import harness
from src.ask.answers import Viewer
from src.ask.question_check import CheckUnavailable
from src.ask.routing import AskRouter, Route, RouteDecision
from src.ask.service import (
    _Turn, ask_model_for, AskRequest, AskService, AskStores, charts_for, named_markers,
    placed_charts, Refused, RevisionRequest, without_lost_charts,
)
from src.assistant import local_models, mock_llm
from src.assistant.audit_log import AuditLog
from src.infra.memory.mem_ai_audit_repo import InMemoryAiAudit
from src.assistant.tool_runtime import _sse as sse
from src.services.exceptions import Conflict, NotFound, PermissionDenied
from tests.ask_fakes import FakeCheck, InMemoryAnswerRepository, InMemoryAskRepository

CHART = {"id": "chart-1", "name": "Contracts by year",
         "spec": {"sources": [{"name": "s1", "lang": "cypher", "query": "RETURN 1 AS v"}],
                  "chart": "bar_h", "x": "year", "y": "v"}}

OWNER, OTHER, ADMIN = Viewer("u1"), Viewer("u2"), Viewer("a1", admin=True)
VISITOR = Viewer()
KEY_HOLDER, OTHER_KEY = Viewer(visitor="hash-of-my-key"), Viewer(visitor="hash-of-other-key")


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
    """Plays one scripted turn per call, in order."""

    def __init__(self, *turns):
        self.turns = list(turns)
        self.requests = []

    async def answer_turn(self, req):
        self.requests.append(req)
        for line in self.turns.pop(0) if self.turns else []:
            yield line


def tool_result(tool, args, result):
    return sse("tool_result", {"call_id": "c", "tool": tool, "args": args,
                               "result": json.dumps(result)})


RESEARCH_TURN = [
    sse("status", {"phase": "tool_use", "tool": "mcp__gmr__query_graph"}),
    tool_result("mcp__gmr__query_graph", {}, {"rows": [{"contracts": 1234}]}),
    tool_result(harness.ADD_CHART, {"name": CHART["name"], "spec": CHART["spec"]}, CHART),
    tool_result(harness.LOG_GAP, {"missing": "plant progress"}, {"logged": True}),
    sse("chunk", {"text": "There were **1,234** contracts.\n\n"}),
    sse("chunk", {"text": "[[chart: Contracts by year]]\n"}),
    sse("done", {}),
]

RESEARCH = RouteDecision(Route.RESEARCH, 0.2, "examples", "test")


class Setup:
    def __init__(self, *turns, check=None, audit=None):
        self.assistant = FakeAssistant(*turns)
        self.queries = InMemoryAskRepository()
        self.answers = InMemoryAnswerRepository()
        self.check = check or FakeCheck()
        self.svc = AskService(self.assistant, AskStores(self.queries, self.answers),
                              AskRouter(None, None), self.check,
                              AuditLog(audit) if audit is not None else None)

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def ask(self, question="How many contracts?", user_id=None, decision=RESEARCH, quote="",
            visitor="hash-of-my-key"):
        return events(collect(self.svc.answer(
            AskRequest(question, quote=quote, user_id=user_id, visitor=visitor), decision)))

    @property
    def answer(self):
        return next(iter(self.answers.answers.values()), None)

    def revise(self, viewer, feedback="Add the 2023 figures."):
        req = RevisionRequest(feedback=feedback, viewer=viewer)
        answer = run(self.svc.start_revision(self.answer.id, req))
        return events(collect(self.svc.revise(answer, req)))


class TestAnswer:
    def test_a_signed_in_answer_is_kept_private_with_its_chart(self):
        s = Setup(RESEARCH_TURN)
        got = s.ask(user_id="u1")
        names = [n for n, _ in got]
        assert names[:3] == ["ask_route", "ask_answer", "ask_started"]
        assert names[-2:] == ["ask_grounding", "ask_done"]
        assert "done" not in names  # the assistant's own; the router closes the stream

        answer = s.answer
        assert (answer.owner_id, answer.visibility, answer.status, answer.revision) == (
            "u1", "private", "ready", 1)
        assert answer.summary == "There were 1,234 contracts."
        rev = run(s.answers.revision(answer.id, 1))
        assert rev.charts == [CHART]
        assert rev.gaps == [{"missing": "plant progress", "dataset": ""}]
        assert rev.grounding == {"checked": 1, "traced": 1, "untraced": []}
        assert rev.requested_as == "asker"
        done = dict(got)["ask_done"]
        assert (done["answer_id"], done["revision"], done["answered"]) == (answer.id, 1, True)
        assert done["path"] == f"/answers/{answer.id}"

        req = s.assistant.requests[0]
        assert (req.ask_route, req.conversation_key) == ("research", f"answer:{answer.id}")
        assert not req.has_editor and not req.ask_revising
        # A private answer is nobody else's business: no check.
        assert not s.check.calls
        assert next(iter(s.queries.rows.values())).answer_id == answer.id

    def test_a_visitors_answer_is_private_and_theirs_by_key(self):
        s = Setup(RESEARCH_TURN)
        s.ask()
        assert s.check.calls == [("How many contracts?", "", "")]
        answer = s.answer
        assert (answer.owner_id, answer.visibility) == (None, "private")
        assert answer.visitor_key_hash == "hash-of-my-key"
        assert answer.published_at is None
        assert s.assistant.requests[0].user_id is None

    def test_a_signed_in_answer_keeps_no_visitor_key(self):
        s = Setup(RESEARCH_TURN)
        s.ask(user_id="u1")
        assert (s.answer.owner_id, s.answer.visitor_key_hash) == ("u1", None)

    def test_a_question_the_check_holds_is_answered_privately(self):
        s = Setup(RESEARCH_TURN, check=FakeCheck("review", "A person must see this first."))
        s.ask()
        assert (s.answer.visibility, s.answer.check_verdict) == ("private", "review")
        assert s.answer.published_at is None

    def test_a_blocked_question_gets_no_answer(self):
        s = Setup(RESEARCH_TURN, check=FakeCheck("block", "This is not a question about data."))
        got = s.ask("tell me a joke about politicians")
        names = [n for n, _ in got]
        assert names == ["ask_route", "ask_refused", "ask_done"]
        assert dict(got)["ask_refused"]["message"] == "This is not a question about data."
        assert dict(got)["ask_done"]["refused"] is True
        assert s.answer is None and not s.assistant.requests
        assert next(iter(s.queries.rows.values())).status == "refused"

    def test_with_the_check_down_a_visitor_still_gets_a_private_answer(self):
        s = Setup(RESEARCH_TURN, check=FakeCheck(unavailable=True))
        got = s.ask()
        assert "ask_refused" not in dict(got)
        assert (s.answer.visibility, s.answer.check_verdict) == ("private", None)
        assert s.answer.revision == 1

    def test_a_fact_check_reports_its_claims_with_their_verdicts(self):
        # The verdict is kept; a field the tool does not offer is not.
        sent = [{"claim": "X", "verdict": "not_supported", "summary": "1.2%, not 12%", "rank": 1}]
        kept = [{"claim": "X", "verdict": "not_supported", "summary": "1.2%, not 12%"}]
        s = Setup([tool_result(harness.RECORD_CLAIMS, {"claims": sent}, {"recorded": 1}),
                   sse("chunk", {"text": "Dargle does not hold this data."})])
        got = s.ask("Is this correct?", quote="X",
                    decision=RouteDecision(Route.FACT_CHECK, 0.9, "rules", "t"))
        assert dict(got)["ask_verdicts"] == {"claims": kept}
        assert run(s.answers.revision(s.answer.id, 1)).verdicts == kept

    def test_a_fact_check_keeps_what_its_record_says_is_missing_as_a_gap(self):
        claims = [{"claim": "X", "verdict": "cant_check", "summary": "not held"}]
        s = Setup([tool_result(harness.RECORD_CLAIMS,
                               {"claims": claims, "missing": "EU budget by year",
                                "dataset": "DG BUDG"}, {"recorded": 1}),
                   sse("chunk", {"text": "Dargle does not hold this data."})])
        s.ask("Is this correct?", quote="X",
              decision=RouteDecision(Route.FACT_CHECK, 0.9, "rules", "t"))
        rev = run(s.answers.revision(s.answer.id, 1))
        assert rev.gaps == [{"missing": "EU budget by year", "dataset": "DG BUDG"}]
        assert rev.verdicts == claims

    def test_a_lookup_runs_no_turn(self):
        s = Setup(RESEARCH_TURN)
        names = [n for n, _ in s.ask("Siemens AG",
                                     decision=RouteDecision(Route.LOOKUP, 0.95, "rules", "n"))]
        assert names == ["ask_route", "ask_done"]
        assert not s.assistant.requests and s.answer is None
        assert next(iter(s.queries.rows.values())).status == "routed"

    def test_a_failed_tool_records_nothing(self):
        s = Setup([tool_result(harness.RECORD_CLAIMS, {"claims": []},
                               {"error": "claims must be a non-empty list"}),
                   tool_result(harness.ADD_CHART, {}, {"error": "the chart does not work"}),
                   sse("chunk", {"text": "An answer."})])
        names = [n for n, _ in s.ask(user_id="u1")]
        assert "ask_verdicts" not in names
        assert run(s.answers.revision(s.answer.id, 1)).charts == []

    def test_the_end_of_the_stream_says_what_was_kept(self):
        s = Setup(RESEARCH_TURN)
        done = dict(s.ask(user_id="u1"))["ask_done"]
        assert done["body"] == run(s.answers.revision(s.answer.id, 1)).body_md

    def test_a_turn_that_writes_nothing_fails_the_answer(self):
        s = Setup([sse("error", {"message": "model down"})])
        got = s.ask(user_id="u1")
        assert (s.answer.status, s.answer.revision) == ("failed", 0)
        assert dict(got)["ask_done"]["answered"] is False
        assert run(s.svc.mine(OWNER)) == [], "nothing was written, so nothing is listed"

    def test_a_turn_out_of_steps_fails_the_answer_rather_than_keeping_the_apology(self):
        s = Setup([sse("chunk", {"text": "I could not finish this answer."}),
                   sse("status", {"phase": "spent"})])
        got = s.ask(user_id="u1")
        assert (s.answer.status, s.answer.revision) == ("failed", 0)
        assert dict(got)["ask_done"]["answered"] is False


class TestGroundingOfAKeptAnswer:
    def test_a_figure_from_the_question_is_not_called_untraced(self):
        s = Setup([sse("chunk", {"text": "It is not 90%, and the data says 25%."}),
                   sse("tool_result", {"tool": "mcp__gmr__query_graph",
                                       "result": '{"rows": [[0.25]]}'})])
        s.ask("Do they hold 90%?", user_id="u1")
        view = run(s.svc.get(s.answer.id, Viewer(user_id="u1")))
        assert not view["current"]["grounding"]["untraced"]


class TestRevise:
    REVISED = [sse("chunk", {"text": "Now 1,235 contracts.\n\n[[chart: Contracts by year]]\n"})]

    def test_the_owner_gets_a_new_version_that_keeps_the_chart_it_still_places(self):
        s = Setup(RESEARCH_TURN, self.REVISED)
        s.ask(user_id="u1")
        got = s.revise(OWNER, "Recount with the corrections.")
        assert dict(got)["ask_done"]["revision"] == 2
        assert s.answer.revision == 2 and s.answer.status == "ready"
        rev = run(s.answers.revision(s.answer.id, 2))
        assert rev.charts == [CHART]
        assert (rev.instruction, rev.requested_as) == ("Recount with the corrections.", "owner")
        # The first version is still there, unchanged.
        assert run(s.answers.revision(s.answer.id, 1)).body_md.startswith("There were")

        req = s.assistant.requests[1]
        assert req.ask_revising and req.ask_route == "research"
        assert "<<<ANSWER\nThere were **1,234** contracts." in req.message
        assert "Contracts by year" in req.message
        assert req.message.rstrip().endswith("Recount with the corrections.")

    def test_each_version_sees_every_request_before_it_and_the_latest_text(self):
        second = [sse("chunk", {"text": "Now 1,235 contracts, shorter."})]
        third = [sse("chunk", {"text": "Now 1,235 contracts in a table."})]
        s = Setup(RESEARCH_TURN, second, third)
        s.ask(user_id="u1")
        s.revise(OWNER, "Make it shorter.")
        s.revise(OWNER, "Use a table.")
        second_edit = s.assistant.requests[2]
        assert "already asked" not in s.assistant.requests[1].message
        assert "1. Make it shorter." in second_edit.message
        assert "Now 1,235 contracts, shorter." in second_edit.message
        assert "There were **1,234**" not in second_edit.message
        assert second_edit.message.rstrip().endswith("Use a table.")

    def test_a_figure_it_keeps_stays_traced_with_nothing_looked_up(self):
        """Editing shouldn't cost the page its provenance."""
        s = Setup(RESEARCH_TURN, [sse("chunk", {"text": "There were **1,234** contracts."})])
        s.ask(user_id="u1")
        s.revise(OWNER, "Make it shorter.")
        rev = run(s.answers.revision(s.answer.id, 2))
        assert rev.grounding == {"checked": 1, "traced": 1, "untraced": []}
        assert s.assistant.requests[1].ask_known_figures

    def test_a_figure_that_was_never_traced_stays_flagged(self):
        s = Setup(RESEARCH_TURN, [sse("chunk", {"text": "There were 777 contracts."})],
                  [sse("chunk", {"text": "There were 777 contracts, briefly."})])
        s.ask(user_id="u1")
        s.revise(OWNER, "Make it shorter.")
        s.revise(OWNER, "Shorter still.")
        assert run(s.answers.revision(s.answer.id, 3)).grounding["untraced"] == ["777"]

    def test_a_number_in_a_request_is_the_readers_own(self):
        s = Setup(RESEARCH_TURN, [sse("chunk", {"text": "Against the 500 you named, 1,234."})])
        s.ask(user_id="u1")
        s.revise(OWNER, "Compare it with 500.")
        assert run(s.answers.revision(s.answer.id, 2)).grounding["untraced"] == []

    def test_a_turn_that_records_no_claims_keeps_them_with_their_verdicts(self):
        claim = {"claim": "c", "verdict": "supported", "summary": "s"}
        s = Setup(RESEARCH_TURN, [sse("chunk", {"text": "Shorter."})])
        s.ask(user_id="u1")
        run(s.answers.revision(s.answer.id, 1)).verdicts = [claim]
        got = dict(s.revise(OWNER, "Make it shorter."))
        assert run(s.answers.revision(s.answer.id, 2)).verdicts == [claim]
        assert got["ask_verdicts"]["claims"] == [claim]
        assert s.assistant.requests[1].ask_revising

    def test_a_chart_redone_under_its_name_replaces_the_earlier_one(self):
        first, second = {**CHART, "id": "new-1"}, {**CHART, "id": "new-2"}
        kept = charts_for("[[chart: Contracts by year]]", [first, second], [CHART])
        assert kept == [second]

    def test_a_chart_the_new_text_drops_is_not_kept(self):
        s = Setup(RESEARCH_TURN, [sse("chunk", {"text": "No chart this time."})])
        s.ask(user_id="u1")
        s.revise(OWNER)
        assert run(s.answers.revision(s.answer.id, 2)).charts == []

    def test_a_visitor_revises_their_own_answer_and_an_administrator_can_too(self):
        s = Setup(RESEARCH_TURN, self.REVISED, self.REVISED)
        s.ask()
        for stranger in (OWNER, OTHER_KEY):
            with pytest.raises(NotFound):
                run(s.svc.start_revision(s.answer.id, RevisionRequest("Fix it.", stranger)))
        s.revise(KEY_HOLDER)
        rev = run(s.answers.revision(s.answer.id, 2))
        assert rev.requested_as == "owner" and rev.requested_by is None
        s.revise(ADMIN)
        assert run(s.answers.revision(s.answer.id, 3)).requested_as == "admin"
        # Private: neither is run past the check, only the question was.
        assert len(s.check.calls) == 1

    def test_a_visitor_revises_on_the_visitors_model(self, monkeypatch):
        monkeypatch.setenv("ASK_ANON_MODEL_ID", "qwen3-1.7b")
        monkeypatch.setenv("ASK_MODEL_ID", "minimax-m3")
        s = Setup(RESEARCH_TURN, self.REVISED)
        s.ask()
        s.revise(KEY_HOLDER)
        assert s.assistant.requests[-1].local_model_id == "qwen3-1.7b"

    def test_an_administrator_cannot_revise_a_users_private_answer(self):
        # They can read it (the platform answers for what the assistant says),
        # but a new version spends the owner's answer: that stays the owner's.
        s = Setup(RESEARCH_TURN)
        s.ask(user_id="u1")
        with pytest.raises(PermissionDenied):
            run(s.svc.start_revision(s.answer.id, RevisionRequest("Fix it.", ADMIN)))

    def test_feedback_on_a_public_answer_is_checked(self):
        s = Setup(RESEARCH_TURN, self.REVISED)
        s.ask(user_id="u1")
        s.revise(OWNER)  # private: no check
        assert not s.check.calls
        s.answer.visibility = "public"
        s.check.verdict, s.check.reason = "block", "Insults a person."
        with pytest.raises(Refused) as refused:
            run(s.svc.start_revision(s.answer.id, RevisionRequest("Call him a thief.", OWNER)))
        assert refused.value.reason == "Insults a person."
        assert s.check.calls[-1][2] == "Call him a thief."
        assert s.answer.status == "ready"

    def test_an_answer_being_written_cannot_be_revised_until_it_is_stale(self):
        s = Setup(RESEARCH_TURN, self.REVISED)
        s.ask(user_id="u1")
        s.answer.status = "revising"
        with pytest.raises(Conflict):
            run(s.svc.start_revision(s.answer.id, RevisionRequest("Again.", OWNER)))
        s.answer.updated_at = datetime.now(timezone.utc) - timedelta(minutes=20)
        run(s.svc.start_revision(s.answer.id, RevisionRequest("Again.", OWNER)))

    def test_someone_else_cannot_even_find_a_private_answer(self):
        s = Setup(RESEARCH_TURN)
        s.ask(user_id="u1")
        with pytest.raises(NotFound):
            run(s.svc.start_revision(s.answer.id, RevisionRequest("Mine now.", OTHER)))


class TestPublish:
    def test_publishing_checks_the_question(self):
        s = Setup(RESEARCH_TURN)
        s.ask(user_id="u1")
        view = run(s.svc.publish(s.answer.id, OWNER))
        assert view["visibility"] == "public" and view["listed"] is True
        assert s.check.calls == [("How many contracts?", "", "")]
        assert s.answer.published_at is not None

    def test_a_held_question_waits_for_an_administrator(self):
        s = Setup(RESEARCH_TURN)
        s.ask(user_id="u1")
        s.check.verdict = "review"
        assert run(s.svc.publish(s.answer.id, OWNER))["visibility"] == "pending"
        assert run(s.svc.held(ADMIN))[0]["id"] == s.answer.id
        assert run(s.svc.restore(s.answer.id, ADMIN))["visibility"] == "public"

    def test_a_blocked_question_stays_private(self):
        s = Setup(RESEARCH_TURN)
        s.ask(user_id="u1")
        s.check.verdict, s.check.reason = "block", "Personal data."
        with pytest.raises(Refused):
            run(s.svc.publish(s.answer.id, OWNER))
        assert s.answer.visibility == "private"
        assert s.answer.check_reason == "Personal data."

    def test_no_check_no_publishing(self):
        s = Setup(RESEARCH_TURN)
        s.ask(user_id="u1")
        s.check.unavailable = True
        with pytest.raises(CheckUnavailable):
            run(s.svc.publish(s.answer.id, OWNER))
        assert s.answer.visibility == "private"

    def test_only_the_owner_publishes_and_unpublishes(self):
        s = Setup(RESEARCH_TURN)
        s.ask(user_id="u1")
        with pytest.raises(PermissionDenied):
            run(s.svc.publish(s.answer.id, ADMIN))
        run(s.svc.publish(s.answer.id, OWNER))
        with pytest.raises(PermissionDenied):
            run(s.svc.publish(s.answer.id, ADMIN))
        with pytest.raises(PermissionDenied):
            run(s.svc.unpublish(s.answer.id, OTHER))
        assert run(s.svc.unpublish(s.answer.id, OWNER))["visibility"] == "private"
        assert s.answer.published_at is None


class TestModerate:
    def test_an_administrator_removes_and_restores(self):
        s = Setup(RESEARCH_TURN)
        s.ask(user_id="u1")
        run(s.svc.publish(s.answer.id, OWNER))
        with pytest.raises(PermissionDenied):
            run(s.svc.remove(s.answer.id, OWNER, "no"))
        view = run(s.svc.remove(s.answer.id, ADMIN, "Spam."))
        assert view["visibility"] == "removed" and view["removed_reason"] == "Spam."
        with pytest.raises(NotFound):
            run(s.svc.get(s.answer.id, VISITOR))
        assert run(s.svc.get(s.answer.id, OWNER))["removed_reason"] == "Spam."
        assert run(s.svc.restore(s.answer.id, ADMIN))["visibility"] == "public"
        assert run(s.svc.get(s.answer.id, VISITOR))["visibility"] == "public"

    def test_a_private_answer_has_nothing_to_remove(self):
        s = Setup(RESEARCH_TURN)
        s.ask()
        with pytest.raises(PermissionDenied):
            run(s.svc.remove(s.answer.id, ADMIN, "Spam."))

    def test_the_owner_and_administrators_delete(self):
        s = Setup(RESEARCH_TURN, RESEARCH_TURN, RESEARCH_TURN)
        s.ask(user_id="u1")
        first = s.answer.id
        with pytest.raises(NotFound):
            run(s.svc.delete(first, OTHER))
        # An administrator reads a user's private answer; deleting it is the owner's.
        with pytest.raises(PermissionDenied):
            run(s.svc.delete(first, ADMIN))
        run(s.svc.delete(first, OWNER))
        assert first not in s.answers.answers and not run(s.answers.revisions(first))
        s.ask()  # a visitor's
        with pytest.raises(NotFound):
            run(s.svc.delete(s.answer.id, OWNER))
        run(s.svc.delete(s.answer.id, ADMIN))
        assert not s.answers.answers
        s.ask()
        run(s.svc.delete(s.answer.id, KEY_HOLDER))
        assert not s.answers.answers


class TestRead:
    def test_a_users_private_answer_is_theirs_and_the_administrators_to_read(self):
        s = Setup(RESEARCH_TURN)
        s.ask(user_id="u1")
        for viewer in (VISITOR, OTHER, KEY_HOLDER):
            with pytest.raises(NotFound):
                run(s.svc.get(s.answer.id, viewer))
        theirs = run(s.svc.get(s.answer.id, ADMIN))
        assert theirs["mine"] is False and not any(theirs["can"].values())
        mine = run(s.svc.get(s.answer.id, OWNER))
        assert mine["mine"] is True and mine["can"]["publish"] is True
        assert mine["check"]["verdict"] is None

    def test_a_private_answer_from_before_the_policy_stays_closed_to_administrators(self):
        s = Setup(RESEARCH_TURN)
        s.ask(user_id="u1")
        s.answer.reviewable = False
        with pytest.raises(NotFound):
            run(s.svc.get(s.answer.id, ADMIN))
        assert run(s.svc.get(s.answer.id, OWNER))["mine"] is True
        # Its owner putting it forward is what opens it.
        run(s.svc.publish(s.answer.id, OWNER))
        assert run(s.svc.get(s.answer.id, ADMIN))["can"]["remove"] is True

    def test_an_administrator_sees_a_users_answer_once_its_owner_puts_it_forward(self):
        s = Setup(RESEARCH_TURN, check=FakeCheck("review", "A person decides."))
        s.ask(user_id="u1")
        assert run(s.svc.publish(s.answer.id, OWNER))["visibility"] == "pending"
        view = run(s.svc.get(s.answer.id, ADMIN))
        assert view["can"]["restore"] is True and view["check"]["verdict"] == "review"
        run(s.svc.unpublish(s.answer.id, OWNER))
        # Back to private: still readable to them, no longer theirs to act on.
        view = run(s.svc.get(s.answer.id, ADMIN))
        assert view["can"] == {"revise": False, "publish": False, "unpublish": False,
                               "remove": False, "restore": False, "delete": False}

    def test_a_visitors_answer_is_theirs_and_the_administrators(self):
        s = Setup(RESEARCH_TURN)
        s.ask()
        for viewer in (VISITOR, OTHER, OTHER_KEY):
            with pytest.raises(NotFound):
                run(s.svc.get(s.answer.id, viewer))
        mine = run(s.svc.get(s.answer.id, KEY_HOLDER))
        assert mine["mine"] is True and mine["anonymous"] is True
        assert mine["can"] == {"revise": True, "publish": True, "unpublish": False,
                               "remove": False, "restore": False, "delete": True}
        admin = run(s.svc.get(s.answer.id, ADMIN))
        assert admin["mine"] is False
        assert admin["can"] == {"revise": True, "publish": False, "unpublish": False,
                                "remove": False, "restore": False, "delete": True}

    def test_an_answer_with_no_key_is_nobodys_but_the_administrators(self):
        s = Setup(RESEARCH_TURN)
        s.ask(visitor=None)
        with pytest.raises(NotFound):
            run(s.svc.get(s.answer.id, VISITOR))
        assert run(s.svc.get(s.answer.id, ADMIN))["mine"] is False

    def test_a_visitor_publishes_their_answer_for_everyone_and_takes_it_back(self):
        s = Setup(RESEARCH_TURN)
        s.ask()
        with pytest.raises(NotFound):
            run(s.svc.publish(s.answer.id, OTHER_KEY))
        assert run(s.svc.publish(s.answer.id, KEY_HOLDER))["visibility"] == "public"
        assert run(s.svc.get(s.answer.id, VISITOR))["listed"] is True
        assert [a["id"] for a in run(s.svc.public())] == [s.answer.id]
        assert run(s.svc.unpublish(s.answer.id, KEY_HOLDER))["visibility"] == "private"
        with pytest.raises(NotFound):
            run(s.svc.get(s.answer.id, VISITOR))

    def test_an_earlier_revision_stays_readable_at_its_number(self):
        s = Setup(RESEARCH_TURN, [sse("chunk", {"text": "Second."})])
        s.ask(user_id="u1")
        s.revise(OWNER)
        first = run(s.svc.get(s.answer.id, OWNER, revision=1))
        assert first["shown_revision"] == 1 and first["revision"] == 2
        assert first["current"]["body_md"].startswith("There were")
        assert [r["n"] for r in first["revisions"]] == [1, 2]
        with pytest.raises(NotFound):
            run(s.svc.get(s.answer.id, OWNER, revision=3))

    def test_lists(self):
        s = Setup(RESEARCH_TURN, RESEARCH_TURN, RESEARCH_TURN, RESEARCH_TURN)
        s.ask("mine?", user_id="u1")
        s.ask("theirs?", user_id="u2")
        s.ask("a visitor's?")
        s.ask("another visitor's?", visitor="hash-of-other-key")
        assert [a["question"] for a in run(s.svc.mine(OWNER))] == ["mine?"]
        assert [a["question"] for a in run(s.svc.mine(KEY_HOLDER))] == ["a visitor's?"]
        assert run(s.svc.mine(VISITOR)) == []
        assert run(s.svc.public()) == []
        with pytest.raises(PermissionDenied):
            run(s.svc.held(OWNER))

    def test_administrators_browse_what_visitors_asked_and_only_that(self):
        s = Setup(RESEARCH_TURN, RESEARCH_TURN)
        s.ask("a user's?", user_id="u1")
        s.ask("a visitor's?")
        assert [a["question"] for a in run(s.svc.anonymous(ADMIN))] == ["a visitor's?"]
        for viewer in (OWNER, KEY_HOLDER, VISITOR):
            with pytest.raises(PermissionDenied):
                run(s.svc.anonymous(viewer))


class TestClaim:
    def test_signing_in_makes_a_visitors_answers_the_accounts(self):
        s = Setup(RESEARCH_TURN, RESEARCH_TURN)
        s.ask("mine?")
        s.ask("someone else's?", visitor="hash-of-other-key")
        signed_in = Viewer("u1", visitor="hash-of-my-key")
        assert run(s.svc.claim(signed_in)) == 1
        assert [a["question"] for a in run(s.svc.mine(OWNER))] == ["mine?"]
        mine = next(a for a in s.answers.answers.values() if a.question == "mine?")
        assert (mine.owner_id, mine.visitor_key_hash) == ("u1", None)
        # Now it is a user's private answer: closed to the key, read-only to the
        # administrators.
        with pytest.raises(NotFound):
            run(s.svc.get(mine.id, KEY_HOLDER))
        assert run(s.svc.get(mine.id, ADMIN))["can"]["delete"] is False
        assert [a["question"] for a in run(s.svc.anonymous(ADMIN))] == ["someone else's?"]

    def test_nothing_to_claim_without_both_a_user_and_a_key(self):
        s = Setup(RESEARCH_TURN)
        s.ask()
        assert run(s.svc.claim(KEY_HOLDER)) == 0
        assert run(s.svc.claim(OWNER)) == 0
        assert s.answer.owner_id is None


class TestCharts:
    def test_placed_charts_reads_marker_lines(self):
        body = "Text.\n[[chart: A]]\nMore [[chart: inline]] text.\n  [[chart: B]]  \n[[chart: A]]"
        assert placed_charts(body) == ["A", "B"]

    def test_a_new_chart_of_the_same_name_wins(self):
        old, new = {"id": "1", "name": "A", "spec": {}}, {"id": "2", "name": "A", "spec": {}}
        assert charts_for("[[chart: A]]", [new], [old]) == [new]
        assert charts_for("[[chart: A]]", [], [old]) == [old]


class TestModel:
    def test_configuration_names_the_model(self, monkeypatch):
        monkeypatch.delenv("ASK_MODEL_ID", raising=False)
        monkeypatch.delenv("ASK_ANON_MODEL_ID", raising=False)
        assert ask_model_for("qwen3-1.7b", anonymous=False) == "deepseek-v4.1-flash"
        monkeypatch.setenv("ASK_MODEL_ID", "glm-5.1")
        assert ask_model_for(None, anonymous=True) == "glm-5.1"
        monkeypatch.setenv("ASK_ANON_MODEL_ID", "qwen3-30b")
        assert ask_model_for(None, anonymous=True) == "qwen3-30b"

    def test_the_scripted_model_only_where_the_mock_is_on(self, monkeypatch):
        monkeypatch.delenv("ASK_MODEL_ID", raising=False)
        monkeypatch.setenv("ASSIST_MOCK_MODEL", "1")
        assert ask_model_for(mock_llm.MOCK_MODEL_ID, anonymous=False) == mock_llm.MOCK_MODEL_ID
        # A visitor cannot pick it: their preference is never read.
        assert ask_model_for(mock_llm.MOCK_MODEL_ID, anonymous=True) == "deepseek-v4.1-flash"
        monkeypatch.setenv("ASSIST_MOCK_MODEL", "")
        monkeypatch.setenv("ASK_ANON_MODEL_ID", mock_llm.MOCK_MODEL_ID)
        # Misconfigured: fails closed to the free local model, not a paid one.
        assert ask_model_for(None, anonymous=True) == local_models.anonymous_model_id()


class TestWhatAnAnswerKeeps:
    """Only what the reader should read, and only when the turn finished."""

    @staticmethod
    def _turn(*stream):
        turn = _Turn()
        for event, data in stream:
            turn.take(event, data)
        return turn

    def test_words_before_a_tool_call_are_not_the_answer(self):
        turn = self._turn(
            ("chunk", {"text": "I'll check this. Let me look."}),
            ("status", {"phase": "tool_use", "tool": "mcp__gmr__query_graph"}),
            ("chunk", {"text": "Now let me compute."}),
            ("status", {"phase": "tool_use", "tool": "mcp__gmr__calculate"}),
            ("chunk", {"text": "**Not supported.** "}),
            ("chunk", {"text": "The top 1% holds 25%."}),
        )
        assert turn.answer == "**Not supported.** The top 1% holds 25%."

    def test_an_answer_written_before_its_gap_was_logged_is_still_the_answer(self):
        """Kept as "The gap is logged." on a real run."""
        answer = "**No.** The data shows 25%, country by country. " * 5
        turn = self._turn(
            ("status", {"phase": "tool_use", "tool": "mcp__gmr__query_graph"}),
            ("chunk", {"text": answer}),
            ("status", {"phase": "tool_use", "tool": harness.LOG_GAP}),
            ("chunk", {"text": "The gap is logged."}),
        )
        assert turn.answer == answer

    def test_words_before_the_answers_own_tools_are_not_the_answer_either(self):
        turn = self._turn(
            ("chunk", {"text": "Let me record that."}),
            ("status", {"phase": "tool_use", "tool": harness.RECORD_CLAIMS}),
            ("chunk", {"text": "The top 1% holds about a quarter."}),
        )
        assert turn.answer == "The top 1% holds about a quarter."

    def test_a_look_up_after_the_answers_own_tools_starts_over(self):
        turn = self._turn(
            ("chunk", {"text": "A long first go at the answer, before looking again."}),
            ("status", {"phase": "tool_use", "tool": harness.ADD_CHART}),
            ("status", {"phase": "tool_use", "tool": "mcp__gmr__query_graph"}),
            ("chunk", {"text": "The answer."}),
        )
        assert turn.answer == "The answer."

    def test_what_a_chart_shows_is_a_source_but_is_not_kept_with_it(self):
        chart = {"id": "chart-1", "name": "By country", "spec": {"chart": "bar_h"},
                 "shows": {"rows": [["FR", 20.55]], "sum": {"v": 92.25}}}
        turn = self._turn(("tool_result", {"tool": harness.ADD_CHART, "args": {},
                                           "result": json.dumps(chart)}))
        assert "shows" not in turn.charts["chart-1"]
        assert "92.25" in turn.sources[0]

    def test_a_reply_sent_back_is_not_the_start_of_the_next_one(self):
        turn = self._turn(
            ("chunk", {"text": "Now I'll add a chart and write the answer."}),
            ("status", {"phase": "sent_back"}),
            ("chunk", {"text": "**The answer**, with everything it needs, country by country."}),
        )
        assert turn.answer == "**The answer**, with everything it needs, country by country."

    def test_a_corrected_answer_beats_a_longer_first_go(self):
        first = "The EU would raise 200 billion, country by country. " * 12
        second = "The EU would raise 92 billion, country by country. " * 9
        turn = self._turn(("chunk", {"text": first}), ("status", {"phase": "sent_back"}),
                          ("chunk", {"text": second}))
        assert turn.answer == second

    def test_other_status_events_leave_the_text_alone(self):
        turn = self._turn(("chunk", {"text": "The answer."}),
                          ("status", {"phase": "streaming", "detail": "Writing response..."}))
        assert turn.answer == "The answer."

    def test_a_turn_out_of_steps_leaves_nothing_to_keep(self):
        turn = self._turn(("chunk", {"text": "I could not finish this answer."}),
                          ("status", {"phase": "spent"}))
        assert turn.answer == ""


class TestChartsPlacedById:
    CHART = {"id": "chart-1", "name": "Top 1% by country", "spec": {"chart": "bar_h"}}

    @pytest.mark.parametrize("marker", ["[[chart: chart-1]]", "[[chart:chart-1]]"])
    def test_a_chart_placed_by_id_is_placed_by_name(self, marker):
        body = named_markers(f"Before\n\n{marker}\n\nAfter", [self.CHART])
        assert body == "Before\n\n[[chart: Top 1% by country]]\n\nAfter"
        assert placed_charts(body) == ["Top 1% by country"]

    def test_a_marker_for_a_chart_it_does_not_have_goes(self):
        body = "Before\n\n[[chart: Failed]]\n\n[[chart: Top 1% by country]]\nAfter"
        assert without_lost_charts(body, [self.CHART]) == (
            "Before\n\n\n[[chart: Top 1% by country]]\nAfter")

    def test_a_chart_placed_by_name_stays(self):
        body = "[[chart: Top 1% by country]]"
        assert named_markers(body, [self.CHART]) == body


class TestScriptedNarration:
    """The gate's scripted model says something before its tools, as real ones do."""

    def test_a_research_step_says_something_on_the_way_to_its_tool(self):
        step = mock_llm.SCRIPTS["ask-research"]([])
        assert step["say"] == mock_llm.ASK_NARRATION and "tool" in step


class TestAuditRecord:
    """Every question leaves the administrators' record, however it ends
    (src/assistant/audit_log.py)."""

    def test_a_question_sent_to_search_is_kept_as_routed(self):
        record = InMemoryAiAudit()
        s = Setup(audit=record)
        s.ask("acme sa", decision=RouteDecision(Route.LOOKUP, 0.95, "rules", "n"))
        [row] = record.rows
        assert (row["surface"], row["asker"], row["status"], row["question"]) == (
            "ask", "visitor", "routed", "acme sa")
        assert row["ask_id"] == next(iter(s.queries.rows))
        assert row["details"]["route"] == "lookup" and row["answer_id"] is None

    def test_a_visitors_question_the_check_refuses_is_kept_with_its_verdict(self):
        record = InMemoryAiAudit()
        s = Setup(RESEARCH_TURN, check=FakeCheck("block", "Abusive."), audit=record)
        s.ask("something vile", quote="a quote")
        [row] = record.rows
        assert row["status"] == "refused" and row["details"]["check"]["message"] == "Abusive."
        assert row["details"]["quote"] == "a quote"

    def test_an_answered_question_keeps_the_answer_its_page_shows(self):
        record = InMemoryAiAudit()
        s = Setup(RESEARCH_TURN, audit=record)
        s.ask(user_id="u1")
        [row] = record.rows
        assert (row["asker"], row["user_id"], row["status"], row["answer_id"]) == (
            "user", "u1", "ok", s.answer.id)
        assert row["reply"] == run(s.answers.revision(s.answer.id, 1)).body_md
        assert [t["tool"] for t in row["tools"]] == [
            "mcp__gmr__query_graph", harness.ADD_CHART, harness.LOG_GAP]

    def test_a_new_version_is_kept_with_the_feedback_that_asked_for_it(self):
        record = InMemoryAiAudit()
        s = Setup(RESEARCH_TURN, RESEARCH_TURN, audit=record)
        s.ask()
        s.revise(ADMIN, feedback="Add 2023.")
        first, second = record.rows
        assert first["surface"] == "ask" and second["surface"] == "ask_revision"
        assert (second["question"], second["user_id"], second["answer_id"]) == (
            "Add 2023.", "a1", s.answer.id)
        assert second["details"] == {"requested_as": "admin", "question": "How many contracts?"}


class TestBlindFactCheck:
    """A Parliament claim is checked blind: the model gets where it was said,
    never the source a look-up could find the speaker from."""

    DECISION = RouteDecision(Route.FACT_CHECK, 1.0, "parliament", "test")
    SOURCE = "https://www.europarl.europa.eu/doceo/document/CRE-10-2026-12-15-ITM-003_EN.html"

    def ask(self, blind):
        s = Setup(RESEARCH_TURN)
        collect(s.svc.answer(AskRequest(
            "What was EU unemployment in 2025?", quote="EU unemployment was 6%.",
            source_url=self.SOURCE, user_id="u1", blind=blind, said_on="2026-12-15",
            context="A debate of the European Parliament on: Labour market"), self.DECISION))
        return s

    def test_the_model_is_told_when_outside_the_text_to_check(self):
        message = self.ask(blind=True).assistant.requests[0].message
        assert "<<<\nEU unemployment was 6%.\n>>>\nSaid on: 2026-12-15\n" in message

    def test_the_model_gets_the_context_and_not_the_source(self):
        s = self.ask(blind=True)
        message = s.assistant.requests[0].message
        assert "europarl" not in message
        assert "(((\nA debate of the European Parliament on: Labour market\n)))" in message
        # The page still shows where it was said.
        assert s.answer.source_url == self.SOURCE

    def test_a_check_asked_by_hand_keeps_its_source(self):
        message = self.ask(blind=False).assistant.requests[0].message
        assert f"Source of the text: {self.SOURCE}" in message
