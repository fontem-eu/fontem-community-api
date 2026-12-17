"""One claim, checked by the ask service as a search-bar fact check would be.

The same service, model, prompt and tools as a fact check asked by a person
(src/ask/service.py, route fact_check), so a claim checked here and one asked
by hand get the same treatment. The question asked is the claim's open
question, the text to check the claim itself with the day it was said.

Blind, like a paper sent for review (owner, 2026-12-17): the check is told
what the debate was about and the passage the claim stands in, never who said
it (context.py). The Parliament's verbatim report stays the answer's source
for its readers, but the model is not given it (AskRequest.blind): from it, a
look-up could find the speaker. The answer is kept under the fact
checker's account and published through the question check, as any owner
publishes one; one the check holds stays private, and the claim keeps its
verdict without a page to link to.

Each check takes its own request scope from the container: its own database
session, so checks can run side by side.
"""
from __future__ import annotations

import json

from dishka import AsyncContainer

from src.ask.answers import Viewer
from src.ask.routing import Route, RouteDecision
from src.ask.service import AskRequest, AskService, Refused
from src.infra.postgres.models import ParliamentClaimModel, ParliamentSpeechModel
from src.parliament_checks import FACT_CHECKER_ID
from src.parliament_checks.context import for_the_check
from src.parliament_checks.pipeline import Outcome
from src.parliament_checks.verdicts import one_verdict

#: How the claims reach the ask service: decided here, not by its router.
DECISION = RouteDecision(route=Route.FACT_CHECK, confidence=1.0, layer="parliament",
                         reason="a claim listed in a European Parliament speech")


def events(line: str) -> tuple[str, dict] | None:
    """An SSE block as (event, data), or None for anything else."""
    name, data = "", None
    for part in line.splitlines():
        if part.startswith("event: "):
            name = part[len("event: "):].strip()
        elif part.startswith("data: "):
            try:
                data = json.loads(part[len("data: "):])
            except ValueError:
                return None
    return (name, data) if name and isinstance(data, dict) else None


def request_for(claim: ParliamentClaimModel, speech: ParliamentSpeechModel) -> AskRequest:
    """The fact check a claim is asked as (src/ask/claims.py `ask_message`),
    blind: with where it was said, without who said it."""
    return AskRequest(query=claim.question,
                      quote=f"{claim.claim} (said on {claim.sitting_date.isoformat()})",
                      source_url=speech.report_url, user_id=FACT_CHECKER_ID, locale="en",
                      context=for_the_check(speech.debate_title, claim.context), blind=True)


def outcome_of(answer_id: str | None, answered: bool, recorded: list[dict]) -> Outcome:
    """What a check's stream says it found."""
    if not answer_id or not answered:
        return Outcome(status="failed", answer_id=answer_id,
                       error="the check wrote no answer")
    summary = " ".join(str(c.get("summary") or "").strip() for c in recorded).strip()
    return Outcome(status="checked", verdict=one_verdict(recorded), summary=summary,
                   answer_id=answer_id)


class AskChecker:  # pylint: disable=too-few-public-methods
    """Checks claims with the ask service from the app's container."""

    def __init__(self, container: AsyncContainer) -> None:
        self._container = container

    async def check(self, claim: ParliamentClaimModel, speech: ParliamentSpeechModel) -> Outcome:
        async with self._container() as scope:
            ask = await scope.get(AskService)
            answer_id, answered, recorded = None, False, []
            async for line in ask.answer(request_for(claim, speech), DECISION):
                parsed = events(line)
                if parsed is None:
                    continue
                name, data = parsed
                if name == "ask_answer":
                    answer_id = data.get("answer_id")
                elif name == "ask_verdicts":
                    recorded = [c for c in data.get("claims") or [] if isinstance(c, dict)]
                elif name == "ask_done":
                    answered = bool(data.get("answered"))
            outcome = outcome_of(answer_id, answered, recorded)
            if outcome.status != "checked":
                return outcome
            try:
                page = await ask.publish(outcome.answer_id, Viewer(user_id=FACT_CHECKER_ID))
                published = page.get("visibility") == "public"
            except Refused:
                published = False
            return Outcome(status=outcome.status, verdict=outcome.verdict,
                           summary=outcome.summary, answer_id=outcome.answer_id,
                           published=published)
