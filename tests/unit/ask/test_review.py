"""A fact check's green or red verdict is recorded only if its review keeps it."""
from __future__ import annotations

import asyncio
import json

import httpx

from src.ask import harness
from src.ask.review import REVIEWS, VerdictReviewer
from src.assistant.tool_budget import new_turn_budget
from src.assistant.tool_runtime import ToolRuntime

MESSAGE = "Is this correct?\n\n<<<\nOver 500,000 jobs created in France since May 2017\n>>>"
RED = {"claim": "Over 500,000 jobs created in France since May 2017",
       "claim_measure": "net jobs created in France from May 2017",
       "data_measure": "employed persons 15-64, annual averages 2017 and 2019",
       "same_measure": True, "verdict": "not_supported",
       "summary": "Employment rose by 385,000 from 2017 to 2019; the annual figures "
                  "cannot isolate a May 2017 start."}


def reviewer(*answers, fail=False):
    """A reviewer whose provider answers each request with the next answer."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        if fail:
            return httpx.Response(503)
        content = answers[min(len(seen), len(answers)) - 1]
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return VerdictReviewer("http://provider", "m", transport=httpx.MockTransport(handler)), seen


def objection(rev, claims, message=MESSAGE):
    return asyncio.run(rev.objection(message, claims))


def test_a_verdict_every_review_keeps_is_recorded():
    keep = json.dumps({"verdict": "not_supported", "reason": "385,000 is below 500,000."})
    rev, seen = reviewer(keep)
    assert objection(rev, [RED]) == ""
    assert len(seen) == REVIEWS


def test_a_verdict_one_review_changes_is_refused_with_its_reason():
    keep = json.dumps({"verdict": "not_supported", "reason": "fine"})
    grey = json.dumps({"verdict": "missing_context",
                       "reason": "annual averages cannot show a May 2017 start."})
    rev, _ = reviewer(keep, grey)
    said = objection(rev, [RED])
    assert "annual averages cannot show a May 2017 start." in said
    assert "Record the claim as missing_context" in said


def test_the_review_reads_the_message_and_the_record():
    rev, seen = reviewer(json.dumps({"verdict": "not_supported", "reason": "r"}))
    objection(rev, [RED])
    sent = json.loads(seen[0]["messages"][1]["content"])
    assert sent["message"] == MESSAGE
    assert sent["record"]["data_measure"] == RED["data_measure"]


def test_grey_verdicts_are_not_reviewed():
    rev, seen = reviewer(json.dumps({"verdict": "supported", "reason": "r"}))
    assert objection(rev, [{**RED, "verdict": "cant_check", "same_measure": False}]) == ""
    assert not seen


def test_a_review_that_fails_keeps_the_verdict():
    rev, _ = reviewer(fail=True)
    assert objection(rev, [RED]) == ""
    rev, _ = reviewer("not json")
    assert objection(rev, [RED]) == ""


def test_without_a_provider_nothing_is_reviewed():
    rev, seen = reviewer(json.dumps({"verdict": "cant_check", "reason": "r"}))
    rev.model = ""
    assert objection(rev, [RED]) == ""
    assert not seen


def test_the_record_tool_refuses_what_its_review_does_not_keep():
    """Through the tool runtime, as a turn records its claim: the turn's
    message reaches the review, and the model reads the refusal."""
    grey = json.dumps({"verdict": "missing_context", "reason": "no May 2017 start."})
    rev, seen = reviewer(grey)
    runtime = ToolRuntime(gmr_api_url="http://fake")
    runtime._reviewer = lambda: rev  # pylint: disable=protected-access

    out, _ = asyncio.run(runtime.dispatch(
        None, harness.RECORD_CLAIMS, {"claims": [RED]}, studio=None, nav_routes=[],
        pending_nav=[], budget=new_turn_budget(10_000, message=MESSAGE), name_cache={}))

    assert json.loads(out)["error"].startswith("not recorded: a review of your record")
    assert json.loads(seen[0]["messages"][1]["content"])["message"] == MESSAGE
