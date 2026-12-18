"""Short calls (the question check, the claims step, a verdict's review) on a
provider that wants fields of its own and answers in blocks, as Mistral 5 Flash
does: it refuses temperature 0 and chat_template_kwargs (HTTP 400/422), takes
reasoning_effort, and sends its thinking and its text as separate blocks.

The Parliament checks' first run on Mistral (2026-12-18) failed every check on
the question check's chat_template_kwargs, and a review read no answer at all.
"""
from __future__ import annotations

import asyncio
import json

import httpx

from src.ask.claims import ClaimExtractor
from src.ask.question_check import QuestionCheck
from src.ask.review import VerdictReviewer
from src.assistant.local_models import SMALL_CALL_ENV, message_text, small_call_options

MISTRAL = json.dumps({"reasoning_effort": "low"})


def mistral_like(answer: dict, seen: list):
    """A provider that refuses the fields Mistral refuses and answers in blocks."""
    def reply(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        if "temperature" in body or "chat_template_kwargs" in body:
            return httpx.Response(422, json={"message": "Extra inputs are not permitted"})
        blocks = [{"type": "thinking", "thinking": [{"type": "text", "text": "Hmm {not json"}]},
                  {"type": "text", "text": json.dumps(answer)}]
        return httpx.Response(200, json={"choices": [{"message": {"content": blocks}}]})
    return httpx.MockTransport(reply)


def test_a_provider_without_fields_of_its_own_gets_the_callers():
    assert small_call_options({"temperature": 0}) == {"temperature": 0}


def test_a_provider_with_fields_of_its_own_gets_only_those(monkeypatch):
    monkeypatch.setenv(SMALL_CALL_ENV, MISTRAL)
    assert small_call_options({"temperature": 0, "chat_template_kwargs": {}}) == {
        "reasoning_effort": "low"}
    monkeypatch.setenv(SMALL_CALL_ENV, "[1, 2]")
    assert small_call_options({"temperature": 0}) == {"temperature": 0}


def test_the_text_of_a_message_is_its_text_blocks_without_the_thinking():
    assert message_text({"content": "plain"}) == "plain"
    assert message_text({"content": [{"type": "thinking", "thinking": []},
                                      {"type": "text", "text": "a"},
                                      {"type": "text", "text": "b"}]}) == "ab"
    assert message_text({"content": None}) == "" and message_text(None) == ""


def test_the_question_check_works_on_such_a_provider(monkeypatch):
    monkeypatch.setenv(SMALL_CALL_ENV, MISTRAL)
    seen = []
    check = QuestionCheck("http://provider", "m", transport=mistral_like(
        {"verdict": "ok", "categories": [], "reason": "a public figure"}, seen))
    result = asyncio.run(check.check("Is EU unemployment 6%?"))
    assert result.verdict == "ok"
    assert seen[0]["reasoning_effort"] == "low"


def test_the_claims_step_works_on_such_a_provider(monkeypatch):
    monkeypatch.setenv(SMALL_CALL_ENV, MISTRAL)
    seen = []
    listed = {"claims": [{"quote": "Prices rose 30%.", "claim": "Prices rose 30% in 2026.",
                          "question": "How much did prices rise?", "in_scope": True}]}
    extractor = ClaimExtractor("http://provider", "m", transport=mistral_like(listed, seen))
    extractor._scope = ("- statistics", 1e18)  # pylint: disable=protected-access
    claims = asyncio.run(extractor.extract("Prices rose 30%."))
    assert [c.claim for c in claims] == ["Prices rose 30% in 2026."]


def test_a_review_reads_its_answer_on_such_a_provider(monkeypatch):
    monkeypatch.setenv(SMALL_CALL_ENV, MISTRAL)
    seen = []
    reviewer = VerdictReviewer("http://provider", "m", transport=mistral_like(
        {"verdict": "missing_context", "reason": "the period differs."}, seen))
    red = {"claim": "c", "claim_measure": "m", "data_measure": "m", "same_measure": True,
           "verdict": "not_supported", "summary": "s"}
    assert "the period differs." in asyncio.run(reviewer.objection("message", [red]))
