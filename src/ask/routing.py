"""Which harness a search-bar query goes to.

Most queries are names ("Siemens AG") and want the keyword results, nothing
more. Some are questions ("how much does a gigafactory cost?") or claims to
check ("Hungary got €22bn in EU funds"), and those are worth a model run. The
run is the expensive part, so the decision is made by the cheapest thing that
can make it, in three layers, and the first one sure of itself decides:

1. Rules. A two-word name is a lookup; selected text with a question about it
   is a fact check. Free and instant.
2. Labelled examples. The query is embedded with LaBSE (fontem-linguistics,
   open, multilingual across the EU's languages) and compared with a few dozen
   examples per route; the route whose nearest examples are closest wins,
   when it wins clearly. Tens of milliseconds, no model run.
3. A small open model (Qwen3 on our llama-server), only when the examples do
   not separate. Optional: unset ``ASK_ROUTER_LLM_URL`` and layer 2's best
   guess stands.

Nothing here decides what is true, only what kind of answer to attempt; a
wrong route costs a button press ("Ask Dargle instead", "Just show results").
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Awaitable, Callable

import httpx
import yaml

from src.assistant.local_models import message_text, small_call_options

logger = logging.getLogger(__name__)


class Route(str, Enum):
    """What kind of answer a query gets."""
    LOOKUP = "lookup"            # keyword results only
    RESEARCH = "research"        # an answer with evidence, plots, a story
    FACT_CHECK = "fact_check"    # the same, with a verdict per claim
    OUT_OF_SCOPE = "out_of_scope"  # not a question about data; no model run


#: The routes that run the assistant.
ANSWERED = frozenset({Route.RESEARCH, Route.FACT_CHECK})


@dataclass(frozen=True)
class RouteDecision:
    route: Route
    #: How sure the layer was: rules say 0.9+, examples their margin between
    #: the best and second-best route, the model a fixed 0.7.
    confidence: float
    #: "rules" | "examples" | "model" | "fallback"
    layer: str
    reason: str

    def as_dict(self) -> dict:
        return {"route": self.route.value, "confidence": round(self.confidence, 3),
                "layer": self.layer, "reason": self.reason,
                "answers": self.route in ANSWERED}


# ── Layer 1: rules ────────────────────────────────────────────

#: First words that make a query a question, in the languages Dargle's
#: visitors write in. Lower-case, accents kept.
_QUESTION_WORDS = frozenset("""
how what which who whom whose why when where is are was were do does did can could
should would will has have had
quanto quanta quantos quantas qual quais quem porque porquê como onde quando
cuánto cuánta cuántos cuántas cuál cuáles quién quiénes por cómo dónde cuándo qué
combien quel quelle quels quelles qui pourquoi comment où quand est-ce
wie wieviel wieviele welche welcher welches wer warum wann wo stimmt gibt ist sind
quante quanti quale quali chi perché dove
ile jaki jaka jakie kto dlaczego gdzie kiedy czy
hoeveel welke wie waarom wanneer waar klopt
kolik který která které kdo proč kde kdy je
hány melyik ki miért hol mikor igaz
""".split())

#: Asking about selected text without wanting a verdict: "give me context",
#: "show me the numbers".
_RESEARCH_ABOUT_QUOTE = re.compile(
    r"\b(context|background|explain|more about|numbers|data on|tell me about|"
    r"contexto|explica|números|kontext|erkläre|zahlen|contexte|explique|chiffres|"
    r"contesto|spiega|numeri|kontekst|wyjaśnij|liczby)\b", re.IGNORECASE)


#: Greetings, thanks and account chores: short like a name, but nothing to
#: look up and nothing to answer from data.
_NOT_DATA = re.compile(
    r"^(hi|hello|hey|hiya|good (morning|afternoon|evening|night)|thanks?( you)?|thank you|"
    r"bom dia|boa (tarde|noite)|olá|ola|obrigad[oa]|bonjour|bonsoir|salut|merci( beaucoup)?|"
    r"hallo|guten (morgen|tag|abend)|danke( schön| sehr)?|hola|buen(os|as) (días|tardes|noches)|"
    r"gracias|ciao|buongiorno|buonasera|grazie( mille)?|dzień dobry|dziękuję|cześć|"
    r"goedemorgen|bedankt|dank je( wel)?|dobrý den|děkuji|jó napot|köszönöm|help|login|log in|"
    r"sign (in|up)|logout|register)( there| all| everyone| dargle)?[\s!.?]*$"
    r"|\b(password|passwort|palavra-passe|mot de passe|contraseña|account settings)\b",
    re.IGNORECASE)


def _words(text: str) -> list[str]:
    return [w for w in re.split(r"\s+", text.strip()) if w]


def looks_like_question(text: str) -> bool:
    words = _words(text)
    if not words:
        return False
    first = words[0].lower().strip("¿¡\"'«“(")
    return text.rstrip().endswith("?") or first in _QUESTION_WORDS


def by_rules(query: str, quote: str = "") -> RouteDecision | None:
    """The cases that need no model to decide, or None."""
    words = _words(query)
    if quote.strip():
        # Text selected on a page and a question about it: the browser
        # extension's "Is this correct?". Research only when they ask for
        # context rather than a verdict.
        if _RESEARCH_ABOUT_QUOTE.search(query):
            return RouteDecision(Route.RESEARCH, 0.9, "rules", "context asked about selected text")
        return RouteDecision(Route.FACT_CHECK, 0.9, "rules", "selected text to check")
    if not words:
        return RouteDecision(Route.LOOKUP, 1.0, "rules", "empty query")
    if len(words) <= 4 and _NOT_DATA.search(query.strip()):
        return RouteDecision(Route.OUT_OF_SCOPE, 0.95, "rules", "a greeting or an account chore")
    if len(words) <= 3 and not looks_like_question(query):
        return RouteDecision(Route.LOOKUP, 0.95, "rules", "a short name")
    return None


# ── Layer 2: nearest labelled examples ────────────────────────

EXAMPLES_PATH = Path(__file__).with_name("route_examples.yaml")


def load_examples(path: Path = EXAMPLES_PATH) -> dict[Route, list[str]]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {Route(name): [str(t) for t in texts if str(t).strip()]
            for name, texts in raw.items()}


Embedder = Callable[[list[str]], Awaitable[list[list[float]]]]


def _normalise(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector)) or 1.0
    return [x / norm for x in vector]


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


class ExampleRouter:
    """Route by the closest labelled examples.

    A route's score is the mean similarity of its ``k`` nearest examples, so
    one stray example cannot carry a route on its own. The examples are
    embedded once, on first use, and held for the life of the process.
    """

    def __init__(self, embed: Embedder, examples: dict[Route, list[str]], k: int = 3,
                 *, embed_examples: Embedder | None = None) -> None:
        self._embed = embed
        # The examples are embedded once per process, a few hundred texts on
        # a cold service; they get their own, patient embedder so the per-query
        # one can stay short and the search box never waits on it.
        self._embed_examples = embed_examples or embed
        self._examples = examples
        self._k = k
        self._vectors: dict[Route, list[list[float]]] | None = None
        self._lock = asyncio.Lock()

    async def _example_vectors(self) -> dict[Route, list[list[float]]]:
        if self._vectors is None:
            async with self._lock:
                if self._vectors is None:
                    vectors: dict[Route, list[list[float]]] = {}
                    for route, texts in self._examples.items():
                        vectors[route] = [_normalise(v)
                                          for v in await self._embed_examples(texts)]
                    self._vectors = vectors
        return self._vectors

    async def warm(self) -> None:
        """Embed the examples now rather than on the first query."""
        await self._example_vectors()

    async def scores(self, query: str) -> dict[Route, float]:
        examples = await self._example_vectors()
        vector = _normalise((await self._embed([query]))[0])
        out: dict[Route, float] = {}
        for route, vectors in examples.items():
            nearest = sorted((_cosine(vector, v) for v in vectors), reverse=True)[:self._k]
            out[route] = sum(nearest) / len(nearest) if nearest else 0.0
        return out

    async def decide(self, query: str) -> RouteDecision:
        scores = await self.scores(query)
        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        (best, top), (_, second) = ranked[0], ranked[1] if len(ranked) > 1 else (None, 0.0)
        return RouteDecision(best, top - second, "examples",
                             f"nearest examples {top:.2f} vs {second:.2f}")


class LinguisticsEmbedder:
    """LaBSE embeddings from fontem-linguistics' /embed_batch."""

    #: The service takes at most 256 texts per call.
    BATCH = 256

    def __init__(self, base_url: str, *, backend: str = "labse-local", timeout: float = 3.0,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.backend = backend
        self.timeout = timeout
        self._transport = transport

    async def __call__(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        async with httpx.AsyncClient(timeout=self.timeout, transport=self._transport) as client:
            for start in range(0, len(texts), self.BATCH):
                response = await client.post(
                    f"{self.base_url}/embed_batch",
                    json={"texts": texts[start:start + self.BATCH], "backend": self.backend})
                response.raise_for_status()
                out.extend(r["vector"] for r in response.json()["results"])
        return out


# ── Layer 3: a small open model ───────────────────────────────

ROUTER_SYSTEM_PROMPT = """\
You sort what people type into the search box of Dargle, a site that holds EU \
public data: procurement contracts, EU grants, lobbyists, companies and their \
owners, sanctions, trade and other statistics, EU law.

Answer with JSON only: {"route": "<route>"} where <route> is one of
- "lookup": a name or a few keywords to look up (a company, a public body, a place).
- "research": a question that needs data to answer (how many, how much, who, which, trends, comparisons).
- "fact_check": a statement or claim to verify against data.
- "out_of_scope": not a question about data (greetings, opinions, help with the site, anything else).
"""


class ModelRouter:
    """One call to an OpenAI-compatible endpoint (our llama-server)."""

    def __init__(self, base_url: str, model: str, *, timeout: float = 4.0,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self._transport = transport

    def request_body(self, query: str) -> dict:
        return {
            "model": self.model,
            "messages": [{"role": "system", "content": ROUTER_SYSTEM_PROMPT},
                         {"role": "user", "content": query[:1000]}],
            "max_tokens": 30,
            "response_format": {"type": "json_object"},
            # Same reason as the discussion moderation call: a label does not
            # need the model to think first, and thinking is most of the time.
            **small_call_options({"temperature": 0,
                                  "chat_template_kwargs": {"enable_thinking": False}}),
        }

    async def decide(self, query: str) -> RouteDecision | None:
        async with httpx.AsyncClient(timeout=self.timeout, transport=self._transport) as client:
            response = await client.post(f"{self.base_url}/v1/chat/completions",
                                         json=self.request_body(query))
        response.raise_for_status()
        content = message_text(response.json()["choices"][0]["message"])
        match = re.search(r'"route"\s*:\s*"(\w+)"', content or "")
        if not match:
            return None
        try:
            route = Route(match.group(1))
        except ValueError:
            return None
        return RouteDecision(route, 0.7, "model", f"small model ({self.model})")


# ── The decision ──────────────────────────────────────────────

class AskRouter:
    """Rules, then examples, then (when configured) the small model."""

    #: Below this margin between the best and second-best route, the examples
    #: are not trusted to decide alone. Calibrated on tests/fixtures/ask_eval.yaml
    #: with scripts/ask_router_eval.py.
    MIN_MARGIN = 0.04

    def __init__(self, examples: ExampleRouter | None, model: ModelRouter | None = None) -> None:
        self._examples = examples
        self._model = model

    @classmethod
    def from_env(cls) -> "AskRouter":
        url = os.environ.get("LINGUISTICS_URL") or (
            "http://fontem-linguistics.linguistics-service.svc.cluster.local:8080")  # NOSONAR - in-cluster service
        examples = ExampleRouter(LinguisticsEmbedder(url, timeout=2.5), load_examples(),
                                 embed_examples=LinguisticsEmbedder(url, timeout=30.0))
        llm_url = os.environ.get("ASK_ROUTER_LLM_URL", "").strip()
        model = (ModelRouter(llm_url, os.environ.get("ASK_ROUTER_MODEL") or "qwen3-4b-q4_k_m")
                 if llm_url else None)
        return cls(examples, model)

    async def warm(self, attempts: int = 5, pause: float = 10.0) -> bool:
        """Embed the labelled examples before anyone asks.

        Otherwise the first question after a restart pays for it, and on a
        cold linguistics service (LaBSE not yet loaded) that call can outlast
        its timeout, so the first question falls back to a guess. A few
        patient attempts; if they all fail, the first query tries again.
        """
        if self._examples is None:
            return False
        for attempt in range(1, attempts + 1):
            try:
                await self._examples.warm()
                return True
            except (httpx.HTTPError, KeyError, ValueError, IndexError) as exc:
                logger.info("ask routing: warm-up %d/%d failed: %r", attempt, attempts, exc)
            if attempt < attempts:
                await asyncio.sleep(pause)
        return False

    async def decide(self, query: str, quote: str = "") -> RouteDecision:
        ruled = by_rules(query, quote)
        if ruled is not None:
            return ruled
        guess: RouteDecision | None = None
        if self._examples is not None:
            try:
                guess = await self._examples.decide(query)
            except (httpx.HTTPError, KeyError, ValueError, IndexError) as exc:
                # %r: a timeout's str() is empty, its type is the message.
                logger.warning("ask routing: examples unavailable: %r", exc)
            if guess is not None and guess.confidence >= self.MIN_MARGIN:
                return guess
        if self._model is not None:
            try:
                decided = await self._model.decide(query)
            except (httpx.HTTPError, KeyError, ValueError, IndexError) as exc:
                logger.warning("ask routing: model unavailable: %r", exc)
                decided = None
            if decided is not None:
                return decided
        if guess is not None:
            return guess
        # Nothing could be asked. A question still deserves an answer attempt;
        # anything else stays a lookup, which is what the search box did before.
        if looks_like_question(query):
            return RouteDecision(Route.RESEARCH, 0.5, "fallback", "a question; routing unavailable")
        return RouteDecision(Route.LOOKUP, 0.5, "fallback", "routing unavailable")
