"""A second look at a fact check's green or red verdict before it is recorded.

The checker says itself whether its data measures what the claim measures
(harness `same_measure`), and on the test set of 2026-12-17 it said so where
its own summary said otherwise: "the annual figures cannot isolate a May 2017
start", then not_supported. A reviewer that gets only the claim and the
checker's record, and looks nothing up, caught those: on the 12 green or red
verdicts of a DeepSeek run, two reviews downgraded the three that broke the
rules and kept six of the seven a professional fact-checker agreed with, for
about $0.0002 a review. One review alone kept one of the three on a second
run, so a verdict stands only if every review keeps it.

A review that fails (the provider down, an answer that is not JSON) keeps the
verdict: the check is no worse than it was without one.
"""
from __future__ import annotations

import asyncio
import json
import logging

import httpx

from src.assistant.local_models import message_text, small_call_options
from src.services.discussion_moderation import auth_headers, default_model, default_url

log = logging.getLogger(__name__)

#: Verdicts a review looks at: the ones the page colours green or red.
REVIEWED = frozenset({"supported", "not_supported"})
#: Independent reviews of each; the verdict stands only if all keep it.
REVIEWS = 2
TIMEOUT_SECONDS = 60.0

SYSTEM_PROMPT = """\
You review a fact checker's verdict before it is published. You get the \
message the checker was given (the claim, when it was said, where) and its \
record: what the claim measures, what the data it used measures, its verdict \
and its one-sentence summary with the figures. You do not look anything up: \
judge whether the verdict follows from the record, by these rules.
- supported or not_supported only when the data measures what the claim \
measures: the same quantity and definition, the same people or things \
counted, the same place, and the claim's period. A group is not its member \
(all solid fossil fuels are not lignite), employed persons in annual \
averages are not jobs created since a month, a share applied to another \
year's population is a derived figure.
- As of the day said: data for a period that ended after the claim was made, \
or published later, cannot judge it.
- Precision: a round fraction holds within five percentage points; a whole \
percentage within one point; "more than X" must be met.
- Too close to call: when the verdict turns on a margin smaller than the \
data's own uncertainty (a few percent of the values compared, a derived \
figure, a grouping choice), the verdict is missing_context.
- If the summary itself says the data cannot show the claim's period, place \
or definition, the verdict cannot be supported or not_supported.
Answer with JSON only: {"verdict": "<the verdict that follows: supported, \
not_supported, partly_supported, missing_context or cant_check>", \
"reason": "<one sentence>"}"""


class VerdictReviewer:  # pylint: disable=too-few-public-methods
    """Reviews on the hosted provider's default model, as moderation runs."""

    def __init__(self, base_url: str | None = None, model: str | None = None, *,
                 timeout: float = TIMEOUT_SECONDS,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.base_url = (default_url() if base_url is None else base_url).rstrip("/")
        self.model = default_model() if model is None else model
        self.timeout = timeout
        self._transport = transport
        self._headers = auth_headers(self.base_url)

    async def objection(self, message: str, claims: list) -> str:
        """Why a recorded green or red verdict does not follow from its
        record, or "" to record it. Grey verdicts are not reviewed."""
        if not self.base_url or not self.model:
            return ""
        for claim in claims:
            if not isinstance(claim, dict) or claim.get("verdict") not in REVIEWED:
                continue
            reviews = await asyncio.gather(*(self._review(message, claim)
                                             for _ in range(REVIEWS)))
            for review in reviews:
                if review and review.get("verdict") not in (None, claim["verdict"]):
                    return (f"a review of your record does not keep {claim['verdict']}: "
                            f"{review.get('reason') or 'no reason given'} Record the claim "
                            f"as {review['verdict']}.")
        return ""

    async def _review(self, message: str, claim: dict) -> dict | None:
        record = {k: claim.get(k) for k in ("claim", "claim_measure", "data_measure",
                                            "same_measure", "verdict", "summary")}
        body = {"model": self.model, "response_format": {"type": "json_object"},
                "max_tokens": 2000, **small_call_options({}),
                "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                             {"role": "user", "content": json.dumps(
                                 {"message": message, "record": record}, ensure_ascii=False)}]}
        try:
            async with httpx.AsyncClient(timeout=self.timeout,
                                         transport=self._transport) as client:
                resp = await client.post(f"{self.base_url}/v1/chat/completions",
                                         json=body, headers=self._headers)
                resp.raise_for_status()
                text = message_text(resp.json()["choices"][0]["message"])
            review = json.loads(text[text.index("{"):text.rindex("}") + 1])
        except (httpx.HTTPError, KeyError, IndexError, ValueError, TypeError) as exc:
            log.warning("a verdict review failed, the verdict stands: %s", exc)
            return None
        return review if isinstance(review, dict) else None
