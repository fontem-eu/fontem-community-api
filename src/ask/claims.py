"""Step one of checking a text: the claims in it that data could settle.

A text to check is rarely one claim. A speech in the European Parliament runs to a
dozen sentences, most of them opinions, calls and thanks, with a figure or two in
between. Checking the whole text in one turn asks a model to find the claims, find
the data and judge them at once, and it does each badly. So a text is checked in
two steps:

  1. here: one call, no tools, lists the factual claims, each restated to stand
     alone and turned into an open question for the data, and says whether it is
     within what Dargle's data can settle (European data, see `scope_block`);
  2. each claim within scope is asked on its own, as a fact check
     (`ask_message`), with the whole agent and its tools.

What Dargle holds comes from fontem-api's catalogue, the sources' own descriptions
and the statistics table, so the scope the model is told cannot drift from the
data.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import asdict, dataclass

import httpx

from src.ask.harness import compose_message
from src.assistant.local_models import message_text, small_call_options
from src.assistant.tool_runtime import _DEFAULT_GMR_API as DEFAULT_GMR_API
from src.services.discussion_moderation import auth_headers, default_model, default_url

logger = logging.getLogger(__name__)

#: Claims listed per text, the most checkable first.
MAX_CLAIMS = 10
#: Longer texts are cut: a plenary speech is a few thousand characters.
MAX_TEXT_CHARS = 20_000
TIMEOUT_SECONDS = 90.0
#: The longest wait before asking again after a 429.
MAX_RETRY_WAIT_S = 30.0
#: The catalogue changes with a deploy or a new data set, not per text.
SCOPE_TTL_S = 6 * 3600

SYSTEM_PROMPT = """\
You read a text someone said or wrote (a speech in the European Parliament, an \
article, a post) and list the factual claims in it that public data could confirm \
or contradict, so that each can be checked on its own.

Dargle, which will check them, holds European public data:
@SCOPE@

- A claim states a fact about the world: a figure, a count, a ranking, a trend, a \
date, an event, a law or decision, how someone voted. Not a claim: opinions, \
judgements, wishes, calls to act, forecasts, causes and motives, rhetorical \
questions, thanks, procedure, the speaker's own story.
- Write each claim so it stands alone: who, what, where and when, with "this", \
"last year", "here" and "we" resolved from the text and from when it was said.
- The text can be in any language. quote: the words exactly as they stand in the \
text, in its language. claim and question: in English, whatever the text's \
language, translated from the text's own words.
- in_scope: true when data of the kind Dargle holds could settle it: EU and \
European countries, EU institutions, EU law and funds, the European Parliament, \
Europe's economy, society and trade. false for facts about the rest of the world \
or that no statistic or public record holds (a toll of a war outside Europe, \
another country's tariffs, what one person went through).
- question: the claim as a neutral, open question to the data, without the \
claim's own figure: "How much did food prices rise in Sweden from 2022 to 2025?"
- At most @MAX@ claims, the most checkable first. A text with none gets an empty \
list.

Answer with JSON only: {"claims": [{"quote": "<the words in the text>", \
"claim": "...", "question": "...", "in_scope": true}]}
"""

#: Added when the text comes with its English translation (the Parliament's, for a
#: speech made in another language), so the claim can be shown in either.
TRANSLATION_RULE = """
The text's English translation follows it. Give each claim one more field, \
quote_en: the same words as they stand in that translation, exactly, so they can \
be found in it. When the text is itself in English, quote_en is the quote.
"""


@dataclass(frozen=True)
class ListedClaim:
    """One checkable claim in a text."""

    quote: str
    claim: str
    question: str
    in_scope: bool
    #: The quote as it stands in the text's English translation, when one was given.
    quote_en: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


class ClaimsUnavailable(Exception):
    """No list: the model could not be reached or did not answer with one."""


def scope_block(catalogue: dict) -> str:
    """What Dargle holds, in a few lines: each source by its label and summary,
    and the statistics by theme. Built from fontem-api's GET /catalogue."""
    lines = [f"- {p['label']}: {p.get('summary', '')}".rstrip(": ")
             for p in catalogue.get("producers") or [] if p.get("label")]
    themes: dict[str, list[str]] = {}
    for dataset in catalogue.get("datasets") or []:
        if dataset.get("label"):
            themes.setdefault(dataset.get("theme") or "other", []).append(dataset["label"])
    if themes:
        lines.append("- Statistics (mostly Eurostat), by theme:")
        lines += [f"  - {theme}: {'; '.join(labels)}" for theme, labels in sorted(themes.items())]
    return "\n".join(lines)


def system_prompt(scope: str, translated: bool = False) -> str:
    prompt = (SYSTEM_PROMPT.replace("@SCOPE@", scope or "- (the catalogue did not answer)")
              .replace("@MAX@", str(MAX_CLAIMS)))
    return prompt + TRANSLATION_RULE if translated else prompt


def _quoted(text: str) -> list[str]:
    return ['"""', text.strip()[:MAX_TEXT_CHARS].replace('"""', '" " "'), '"""']


def user_message(text: str, said_on: str = "", source: str = "", translation: str = "") -> str:
    lines = []
    if said_on.strip():
        lines.append(f"Said or published on: {said_on.strip()}")
    if source.strip():
        lines.append(f"Source: {source.strip()}")
    lines += ["The text:", *_quoted(text)]
    if translation.strip():
        lines += ["Its English translation:", *_quoted(translation)]
    return "\n".join(lines)


def parse(content: str) -> list[ListedClaim]:
    """The model's list, kept only where each claim has its parts."""
    data = json.loads(content)
    claims = data.get("claims") if isinstance(data, dict) else None
    if not isinstance(claims, list):
        raise ValueError("no claims list")
    out = []
    for item in claims[:MAX_CLAIMS]:
        if not isinstance(item, dict):
            continue
        claim = str(item.get("claim") or "").strip()
        question = str(item.get("question") or "").strip()
        if claim and question:
            out.append(ListedClaim(quote=str(item.get("quote") or "").strip(), claim=claim,
                                   question=question, in_scope=item.get("in_scope") is not False,
                                   quote_en=str(item.get("quote_en") or "").strip()))
    return out


def retry_wait(response: httpx.Response, attempt: int) -> float:
    """How long to wait after a 429: what the provider asks for (its JSON's
    retry_after_s, else Retry-After), at least a doubling backoff, at most
    MAX_RETRY_WAIT_S."""
    asked = 0.0
    try:
        asked = float(response.json()["error"]["retry_after_s"])
    except (ValueError, KeyError, TypeError):
        try:
            asked = float(response.headers.get("retry-after") or 0)
        except ValueError:
            asked = 0.0
    return min(MAX_RETRY_WAIT_S, max(asked, 2.0 ** attempt))


def ask_message(claim: ListedClaim, said_on: str = "", source_url: str = "") -> str:
    """Step two: one claim, as the fact check the agent is asked. The open
    question leads; the claim is quoted as the text to check."""
    return compose_message(claim.question, claim.claim, source_url, said_on=said_on)


class ClaimExtractor:  # pylint: disable=too-many-instance-attributes
    """One call to an OpenAI-compatible chat endpoint per text."""

    # One argument per thing the call needs, as QuestionCheck takes them.
    # pylint: disable-next=too-many-arguments
    def __init__(self, base_url: str | None = None, model: str | None = None, *,
                 catalogue_url: str = "", timeout: float = TIMEOUT_SECONDS,
                 transport: httpx.AsyncBaseTransport | None = None,
                 retries: int = 0, sleep=asyncio.sleep) -> None:
        self.base_url = (default_url() if base_url is None else base_url).rstrip("/")
        self.model = default_model() if model is None else model
        self.catalogue_url = catalogue_url.rstrip("/")
        self.timeout = timeout
        self._transport = transport
        self._headers = auth_headers(self.base_url)
        self._scope = ("", 0.0)
        #: How often to ask again when the provider answers 429: never for a
        #: person waiting on the search bar; a batch (src/parliament_checks) waits.
        self.retries = retries
        self._sleep = sleep

    @classmethod
    def from_env(cls, retries: int = 0) -> "ClaimExtractor":
        """ASK_CLAIMS_* first, then the question check's model."""
        gmr = os.environ.get("GMR_API_INTERNAL", DEFAULT_GMR_API).rstrip("/")
        return cls(retries=retries,
            base_url=(os.environ.get("ASK_CLAIMS_LLM_URL") or os.environ.get("ASK_CHECK_LLM_URL")
                      or default_url()),
            model=os.environ.get("ASK_CLAIMS_MODEL") or os.environ.get("ASK_CHECK_MODEL")
            or default_model(),
            catalogue_url=f"{gmr}/catalogue")

    async def scope(self) -> str:
        """The scope block, cached; stale rather than empty when a refresh fails."""
        text, at = self._scope
        if text and time.time() - at < SCOPE_TTL_S:
            return text
        try:
            async with httpx.AsyncClient(timeout=10.0, transport=self._transport) as client:
                resp = await client.get(self.catalogue_url)
                resp.raise_for_status()
                text = scope_block(resp.json())
                self._scope = (text, time.time())
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("claims: catalogue unavailable (%s)", type(exc).__name__)
        return text

    async def audit_setup(self, translated: bool):
        """What a claims step runs with, for the Parliament checks' audit log:
        the model, its address and the system prompt it sends."""
        # Imported here: src.parliament_checks imports this module.
        from src.parliament_checks.audit import claims_setup  # pylint: disable=import-outside-toplevel
        return claims_setup(self.model, self.base_url,
                            system_prompt(await self.scope(), translated))

    # One argument per part of the message, as `extract` takes them.
    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def request_body(self, scope: str, text: str, said_on: str = "", source: str = "",
                     translation: str = "") -> dict:
        return {
            "model": self.model,
            "messages": [{"role": "system",
                          "content": system_prompt(scope, bool(translation.strip()))},
                         {"role": "user",
                          "content": user_message(text, said_on, source, translation)}],
            **small_call_options({"temperature": 0}),
            # A list with both quotes is longer: ten claims, each quoted twice.
            "max_tokens": 4000 if translation.strip() else 3000,
            "response_format": {"type": "json_object"},
        }

    async def extract(self, text: str, said_on: str = "", source: str = "",
                      translation: str = "") -> list[ListedClaim]:
        """The text's claims. With `translation` (its English), each also says
        where it stands in that translation (`quote_en`)."""
        body = self.request_body(await self.scope(), text, said_on, source, translation)
        for attempt in range(self.retries + 1):
            try:
                async with httpx.AsyncClient(timeout=self.timeout,
                                             transport=self._transport) as client:
                    response = await client.post(f"{self.base_url}/v1/chat/completions",
                                                 json=body, headers=self._headers)
            except httpx.HTTPError as exc:
                raise ClaimsUnavailable(f"{type(exc).__name__}: {exc}") from exc
            if response.status_code != 429 or attempt == self.retries:
                break
            await self._sleep(retry_wait(response, attempt))
        if response.status_code != 200:
            raise ClaimsUnavailable(f"HTTP {response.status_code}: {response.text[:200]}")
        try:
            return parse(message_text(response.json()["choices"][0]["message"]))
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ClaimsUnavailable(f"no claims list: {exc}") from exc
