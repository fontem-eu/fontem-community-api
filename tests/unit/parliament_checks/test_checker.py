"""One claim checked by the ask service: what is asked, and what is kept."""
# pylint: disable=missing-function-docstring
from __future__ import annotations

import asyncio
from datetime import date

from src.ask.service import AskService, Refused
from src.assistant.tool_runtime import _sse as sse
from src.infra.postgres.models import ParliamentClaimModel, ParliamentSpeechModel
from src.parliament_checks import FACT_CHECKER_ID
from src.ask import harness
from src.parliament_checks.checker import AskChecker, check_setup, events, request_for


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def claim():
    return ParliamentClaimModel(
        id="c1", speech_id="s1", debate_id="D1", sitting_date=date(2026, 12, 15),
        person_id="1", position=0, quote="q", quote_en="q",
        claim="EU unemployment was 6% in 2025.", question="What was EU unemployment in 2025?",
        in_scope=True, status="checking",
        context="Unemployment in the EU was 6% in 2025, as I said in my report.")


def speech():
    return ParliamentSpeechModel(
        speech_id="s1", debate_id="D1", sitting_date=date(2026, 12, 15), person_id="1",
        language="en", report_url="https://www.europarl.europa.eu/doceo/x.html",
        debate_title="Labour market in the EU", claims=1)


class FakeAsk:
    """The ask service's stream for one fact check, and its publish."""

    def __init__(self, recorded, answered=True, refuse=False):
        self.recorded, self.answered, self.refuse = recorded, answered, refuse
        self.asked, self.published = [], []
        #: The record tool's calls the stream reports, as (args, result).
        self.records = []

    async def answer(self, req, decision):
        self.asked.append((req, decision))
        yield sse("ask_route", {"route": decision.route.value})
        yield sse("ask_answer", {"answer_id": "a1", "visibility": "private"})
        yield "event: chunk\ndata: {\"text\": \"...\"}\n\n"
        for args, result in self.records:
            yield sse("tool_result", {"tool": "mcp__gmr__ask_record_claims", "args": args,
                                      "result": result})
        if self.recorded:
            yield sse("ask_verdicts", {"claims": self.recorded})
        yield sse("ask_done", {"answer_id": "a1", "answered": self.answered})

    async def publish(self, answer_id, viewer):
        self.published.append((answer_id, viewer.user_id))
        if self.refuse:
            raise Refused("held")
        return {"id": answer_id, "visibility": "public"}


class Container:
    """A request scope that hands out the fake ask service."""

    def __init__(self, ask):
        self.ask = ask

    def __call__(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, kind):
        assert kind is AskService
        return self.ask


def test_a_claim_is_asked_as_a_fact_check_under_the_fact_checkers_account():
    req = request_for(claim(), speech())
    assert req.query == "What was EU unemployment in 2025?"
    assert req.quote == "EU unemployment was 6% in 2025."
    assert req.said_on == "2026-12-15"
    assert req.source_url == "https://www.europarl.europa.eu/doceo/x.html"
    assert req.user_id == FACT_CHECKER_ID


def test_it_is_asked_blind_with_where_it_was_said():
    req = request_for(claim(), speech())
    assert req.blind is True
    assert req.context == (
        "A debate of the European Parliament on: Labour market in the EU\n"
        "The passage the text comes from: Unemployment in the EU was 6% in 2025, "
        "as I said in my report.")


def test_its_verdict_summary_and_published_page_are_kept():
    ask = FakeAsk([{"claim": "EU unemployment was 6%", "verdict": "supported",
                    "summary": "Eurostat une_rt_a gives 5.9% for 2025."}])
    outcome = run(AskChecker(Container(ask)).check(claim(), speech()))
    assert (outcome.status, outcome.verdict, outcome.answer_id, outcome.published) == \
        ("checked", "supported", "a1", True)
    assert outcome.summary == "Eurostat une_rt_a gives 5.9% for 2025."
    assert ask.asked[0][1].route.value == "fact_check"
    assert ask.published == [("a1", FACT_CHECKER_ID)]


def test_a_page_the_question_check_holds_keeps_its_verdict_but_is_not_published():
    ask = FakeAsk([{"claim": "c", "verdict": "not_supported", "summary": "s"}], refuse=True)
    outcome = run(AskChecker(Container(ask)).check(claim(), speech()))
    assert outcome.verdict == "not_supported" and outcome.published is False


def test_a_failed_check_keeps_what_went_wrong():
    """A spent provider budget read as "the check wrote no answer" (2026-12-18)."""
    ask = FakeAsk([], answered=False)
    original = ask.answer

    async def answer(req, decision):
        async for line in original(req, decision):
            if line.startswith("event: ask_done"):
                yield sse("error", {"error": "HTTP 402: Workspace spending limit of 10 EUR reached"})
            yield line
    ask.answer = answer
    outcome = run(AskChecker(Container(ask)).check(claim(), speech()))
    assert outcome.status == "failed"
    assert "spending limit" in outcome.error


def test_a_check_that_wrote_no_answer_failed_and_publishes_nothing():
    ask = FakeAsk([], answered=False)
    outcome = run(AskChecker(Container(ask)).check(claim(), speech()))
    assert outcome.status == "failed" and not ask.published


def test_only_whole_event_blocks_are_read():
    assert events(sse("ask_done", {"answered": True})) == ("ask_done", {"answered": True})
    assert events("event: chunk\ndata: not json\n\n") is None
    assert events(": keep-alive\n\n") is None


def test_the_audit_log_gets_the_message_and_every_record_refused_or_kept():
    ask = FakeAsk([{"claim": "EU unemployment was 6%", "verdict": "cant_check",
                    "summary": "Dargle holds a different measure."}])
    red = {"claims": [{"claim": "c", "verdict": "not_supported", "same_measure": True}]}
    grey = {"claims": [{"claim": "c", "verdict": "cant_check", "same_measure": False}]}
    ask.records = [(red, '{"error": "not recorded: a review of your record ..."}'),
                   (grey, '{"recorded": 1}')]
    outcome = run(AskChecker(Container(ask)).check(claim(), speech()))
    assert [r["args"]["claims"][0]["verdict"] for r in outcome.records] == [
        "not_supported", "cant_check"]
    assert "not recorded" in outcome.records[0]["result"]
    # What the model was given: the claim, its date and setting, never the source.
    assert "<<<\nEU unemployment was 6% in 2025.\n>>>\nSaid on: 2026-12-15" in outcome.request
    assert "europarl" not in outcome.request


def test_a_checks_setup_names_its_model_provider_and_prompts(monkeypatch):
    monkeypatch.setenv("HOSTED_LLM_PROVIDER", "Mistral")
    monkeypatch.setenv("HOSTED_LLM_BASE_URL", "https://api.mistral.ai/v1")
    monkeypatch.setenv("HOSTED_LLM_MODELS", '{"deepseek-v4.1-flash": {"served_name": '
                       '"mistral-5-flash", "price_usd": [0.21, 0.025, 0.6]}}')
    monkeypatch.setenv("APP_VERSION", "v123")
    first = check_setup()
    assert (first.model, first.provider, first.code_version) == ("mistral-5-flash", "Mistral",
                                                                "v123")
    assert first.texts["fact_check_system"] == harness.fact_check_prompt()
    assert set(first.prompts) == {"fact_check_system", "record_tool", "review_system"}
    monkeypatch.setenv("HOSTED_LLM_MODELS", '{"deepseek-v4.1-flash": {"served_name": '
                       '"deepseek-4-1-flash-1214", "price_usd": [0.3, 0.012, 1.2]}}')
    # Another model is another setup, whose claims a recheck takes; a release is not.
    assert check_setup().key != first.key
    monkeypatch.setenv("APP_VERSION", "v124")
    monkeypatch.setenv("HOSTED_LLM_MODELS", '{"deepseek-v4.1-flash": {"served_name": '
                       '"mistral-5-flash", "price_usd": [0.21, 0.025, 0.6]}}')
    assert check_setup().key == first.key
