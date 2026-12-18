"""The built-in models a user may choose between.

Curated rather than discovered. llama-server's router will happily list
whatever GGUF files sit in its directory, and those filenames carry a
quantisation and a build that we change without telling anyone. The id a
user picks is ours; the filename is a mapping.

It also bounds what a caller can ask for. The id travels from the browser,
and "serve whatever the client names" would let anyone load an arbitrary
file out of the model directory.

`label` is the model's actual name, and it is served from here rather than
translated. Model names are proper nouns — "Qwen3 4B" is Qwen3 4B in every
language — so putting them through i18n would only create 24 opportunities
to get a product name wrong.
"""
from dataclasses import dataclass, replace
from typing import cast
from urllib.parse import urlsplit

#: What a signed-in user's assistant runs unless they chose otherwise, what a
#: signed-out visitor's runs, and what writes answers (src/ask/service.py). The
#: owner's choice, 2026-11-04, from evals/results/2026-11-04-answer-bench.md: best
#: value of 12 models.
HOSTED_DEFAULT_ID = "deepseek-v4.1-flash"

#: Stable id used in the API and stored against the user. Never a filename.
#:
#: What an id we don't know resolves to. Until 2026-11-17 that was the free local
#: Qwen3 1.7B, which also served every signed-out visitor; the owner retired it
#: from the assistant that day ("too bad" to put in front of anyone), so there is
#: one model on offer and everyone gets it. Its money is bounded by the per-user
#: cap (src/assistant/spending.py) for people and by the visitors' daily cap for
#: everyone else.
DEFAULT_MODEL_ID = HOSTED_DEFAULT_ID

#: Overrides HOSTED_DEFAULT_ID for a deployment's signed-in default. Testing,
#: staging and dast set it to the scripted model, so the e2e suite's accounts
#: and the scanner don't spend money.
DEFAULT_ENV = "ASSIST_DEFAULT_MODEL_ID"

#: The same for signed-out visitors' chat turns, read by `anonymous_model_id`.
#: Only the scripted model (where it exists) or an offered model is honoured.
ANON_ENV = "ASSIST_ANON_MODEL_ID"


#: The hosted provider: models we pay for ourselves, as opposed to llama-server.
#: A turn on one spends platform money rather than CPU, which is why `offered()`
#: hides a model unless the provider is configured and serves it.
#:
#: Which provider it is, is configuration and nothing else (owner, 2026-12-15:
#: switching provider must be "a config-only change"). It speaks the OpenAI
#: chat-completions protocol at HOSTED_LLM_BASE_URL with HOSTED_LLM_API_KEY, and
#: HOSTED_LLM_MODELS says which of the models below it serves, under what name,
#: at what price:
#:
#:     {"deepseek-v4.1-flash": {"served_name": "deepseek-4-1-flash-1214",
#:                              "price_usd": [0.30, 0.012, 1.20]}}
#:
#: A model it does not list is not offered: there is no provider default for a
#: model name or a price. HOSTED_LLM_PROVIDER is its name as readers see it in a
#: note ("Hosted by Verda"); never in a label. Nebius served these until
#: 2026-12-15, Verda since. (OpenRouter was a second provider until 2026-10-14.)
HOSTED_PROVIDER = "hosted"

BASE_URL_ENV = "HOSTED_LLM_BASE_URL"
KEY_ENV = "HOSTED_LLM_API_KEY"
NAME_ENV = "HOSTED_LLM_PROVIDER"
MODELS_ENV = "HOSTED_LLM_MODELS"
#: Whether the provider puts the running usage total in every chunk of a
#: stream (Nebius did; Verda reports it once, at the end). See
#: pydantic_ai_client._usage_settings.
CONTINUOUS_USAGE_ENV = "HOSTED_LLM_CONTINUOUS_USAGE"

#: The caveat shown next to a hosted model; {provider} is HOSTED_LLM_PROVIDER.
_LEAVES_THE_CLUSTER = "Hosted by {provider} — your question leaves the cluster."


def _env(name: str) -> str:
    import os                       # pylint: disable=import-outside-toplevel
    return os.environ.get(name, "").strip()


#: The request fields a short call sends (a question check, a moderation
#: verdict, a route, a claims list, a verdict's review) to keep the model's
#: thinking short and its sampling steady, when the provider has its own (JSON).
#: Mistral 5 Flash refuses temperature 0 and chat_template_kwargs, which the
#: others take, and is steered with reasoning_effort (2026-12-18).
SMALL_CALL_ENV = "HOSTED_LLM_SMALL_CALL"


def small_call_options(default: dict) -> dict:
    """The provider's fields for a short call, or the caller's `default`."""
    import json                     # pylint: disable=import-outside-toplevel
    import logging                  # pylint: disable=import-outside-toplevel
    raw = _env(SMALL_CALL_ENV)
    if not raw:
        return dict(default)
    try:
        options = json.loads(raw)
    except ValueError:
        options = None
    if not isinstance(options, dict):
        logging.getLogger(__name__).error("%s is not a JSON object; using the defaults",
                                          SMALL_CALL_ENV)
        return dict(default)
    return options


def message_text(message: dict | None) -> str:
    """A chat completion message's text. Most providers send a string; Mistral's
    reasoning models send blocks, the thinking first and then the text, and
    only the text is the answer."""
    content = (message or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(block.get("text") or "") for block in content
                       if isinstance(block, dict) and block.get("type") == "text")
    return ""


def hosted_provider_name() -> str:
    """The hosted provider's name as a reader sees it, or a neutral word."""
    return _env(NAME_ENV) or "an external provider"


def hosted_served_models() -> dict[str, tuple[str, tuple[float, float, float]]]:
    """Our model id -> (the provider's name for it, its dollar prices per million
    tokens as (input, cached input, output)). A malformed entry is left out
    rather than guessed at: a model with no price would be served unmetered."""
    import json                     # pylint: disable=import-outside-toplevel
    import logging                  # pylint: disable=import-outside-toplevel
    raw = _env(MODELS_ENV)
    if not raw:
        return {}
    try:
        table = json.loads(raw)
    except ValueError:
        logging.getLogger(__name__).error("%s is not JSON; no hosted model is offered",
                                          MODELS_ENV)
        return {}
    out: dict[str, tuple[str, tuple[float, float, float]]] = {}
    for model_id, spec in (table.items() if isinstance(table, dict) else ()):
        try:
            served = str(spec["served_name"]).strip()
            price = tuple(float(x) for x in spec["price_usd"])
        except (KeyError, TypeError, ValueError):
            served, price = "", ()
        if not served or len(price) != 3 or any(x < 0 for x in price):
            logging.getLogger(__name__).error(
                "%s: %r needs a served_name and price_usd [input, cached, output]; left out",
                MODELS_ENV, model_id)
            continue
        out[str(model_id).strip().lower()] = (served, price)  # type: ignore[assignment]
    return out


def continuous_usage() -> bool:
    """Whether the provider streams running usage totals (CONTINUOUS_USAGE_ENV)."""
    return _env(CONTINUOUS_USAGE_ENV).lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class LocalModel:  # pylint: disable=too-many-instance-attributes
    """One offered model. `served_name` is what the provider calls it."""

    id: str
    label: str
    served_name: str
    #: Generation speed measured on the current hardware, tokens/sec, so
    #: "faster" is a number the user can see rather than a promise.
    tokens_per_second: int
    #: Usable context. EuroLLM was trained at 4096 and the others far
    #: beyond what we ask for, so this is the one that actually bites.
    context_tokens: int
    #: Shown as a caveat next to the model. Empty for the ones with none.
    note: str = ""
    #: Empty for a model llama-server runs in-cluster. Set to a hosted
    #: provider for one we pay per token for — the turn then leaves the
    #: cluster and costs money, so the two are not interchangeable.
    provider: str = ""
    #: Whether replies open with a reasoning trace before the answer. A
    #: reasoning model needs a reply budget several times a direct
    #: answerer's, or the budget is spent before the first answer token —
    #: measured, not assumed: MiniMax at 900 tokens truncated on every
    #: prompt of an eval run before emitting any answer.
    reasoning: bool = False
    #: Evaluation budgets: the configuration this model would actually be
    #: deployed with, per model rather than one global constant pretending
    #: to fit a 1.7B and a frontier reasoner at once. The eval harness
    #: reads these; CLI flags override them.
    eval_max_rounds: int = 6
    eval_max_tokens: int = 900
    #: What a SERVED turn may generate. Deliberately generous, and
    #: deliberately not `eval_max_tokens`: an eval wants a short leash so a
    #: run is cheap and comparable, a user wants their answer finished.
    #:
    #: This exists because the serving path set no ceiling at all, so
    #: whatever the provider defaults to applied — and pydantic-ai turns a
    #: truncated reply into `Model token limit (provider default) exceeded
    #: before any response was generated`, which is what an author saw
    #: mid-article. Naming a number makes the ceiling ours, high, and
    #: visible in the error if it is ever hit.
    #:
    #: Reasoning models override it upward: their thinking is spent before
    #: the first answer token, so the same budget buys far less answer.
    reply_max_tokens: int = 8_000
    #: Whether people can pick it in the chat panel. False for a model only the
    #: service chooses (ASK_MODEL_ID, ASK_ANON_MODEL_ID): the price of a model is
    #: a decision about who spends it, and the panel's list is open to everyone.
    in_chat: bool = True
    #: Dollars per million tokens, as (input, cached input, output). None for a
    #: model that costs us nothing per token. For a hosted model it comes from
    #: HOSTED_LLM_MODELS, never from here. What the daily cap counts
    #: (src/assistant/spending.py).
    price_usd: tuple[float, float, float] | None = None

    @property
    def hosted(self) -> bool:
        """Whether a turn on this model spends money rather than CPU."""
        return bool(self.provider)


#: Order matters — this is the order the UI offers them in.
#:
#: Every entry is hosted. The local models left the assistant one by one: the 4B
#: and 8B on 2026-10-14 (they share one integrated GPU with discussion moderation,
#: which still runs the 4B), the 1.7B on 2026-11-17. A local one could come back
#: as an entry with no `provider`; `resolve_route` still serves those from
#: llama-server.
#:
#: The label is the model's name alone (owner, 2026-12-15): where a question
#: goes is said once, in the note beside it and in the privacy policy, by the
#: provider's configured name. A hosted entry has no served name or price of
#: its own: the provider's configuration gives both (HOSTED_LLM_MODELS).
#:
#: DeepSeek V4.1 Flash is the one people get (owner, 2026-11-04 and 2026-11-17).
#: The others stay for the evaluation harness and ASK_MODEL_ID, with in_chat=False.
LOCAL_MODELS: tuple[LocalModel, ...] = (
    LocalModel(
        id="qwen3-30b", label="Qwen3 30B A3B",
        served_name="",
        provider=HOSTED_PROVIDER,
        # Hosted throughput is not ours to measure and varies with their load.
        # The figure is indicative, not a promise like the local ones.
        tokens_per_second=60, context_tokens=131072,
        in_chat=False,
        note=_LEAVES_THE_CLUSTER,
    ),
    LocalModel(
        id="gpt-oss-120b", label="GPT-OSS 120B",
        served_name="",
        provider=HOSTED_PROVIDER,
        tokens_per_second=45, context_tokens=131072,
        in_chat=False,
        note="Fastest of these, and the least reliable at opening pages: it "
             "never navigated in our evaluation.",
    ),
    LocalModel(
        id="qwen3.5-397b", label="Qwen3.5 397B A17B",
        served_name="",
        provider=HOSTED_PROVIDER,
        tokens_per_second=40, context_tokens=131072,
        reasoning=True, eval_max_rounds=12, eval_max_tokens=4000,
        reply_max_tokens=32_000,
        in_chat=False,
        note="Thorough but long-winded: it took 122 tool calls across our "
             "evaluation fixture where the 8B took 15.",
    ),
    LocalModel(
        id="minimax-m3", label="MiniMax M3",
        served_name="",
        provider=HOSTED_PROVIDER,
        # 1M, not the 131072 this said until 2026-09-01. Read back from
        # the provider (GET /v1/models?verbose=true reports
        # context_length 1048576 for MiniMaxAI/MiniMax-M3, a 428B MoE
        # reasoning model served on B200). The old figure was a copy of
        # the Qwen entries above it and understated the window by 8x,
        # which matters here because context_tokens is what decides the
        # schema tier and the compact tool surface.
        tokens_per_second=40, context_tokens=1048576,
        reasoning=True, eval_max_rounds=12, eval_max_tokens=4000,
        reply_max_tokens=32_000,
        in_chat=False,
        note=_LEAVES_THE_CLUSTER,
    ),
    LocalModel(
        id=HOSTED_DEFAULT_ID, label="DeepSeek V4.1 Flash",
        served_name="",
        provider=HOSTED_PROVIDER,
        tokens_per_second=40, context_tokens=1048576,
        reasoning=True, eval_max_rounds=12, eval_max_tokens=4000,
        reply_max_tokens=32_000,
        note=_LEAVES_THE_CLUSTER,
    ),
    LocalModel(
        id="kimi-k3", label="Kimi K3",
        served_name="",
        provider=HOSTED_PROVIDER,
        tokens_per_second=40, context_tokens=1048576,
        reasoning=True, eval_max_rounds=12, eval_max_tokens=4000,
        reply_max_tokens=32_000, in_chat=False,
        note="About $0.56 an answer (Nebius's prices, 2026-11).",
    ),
    LocalModel(
        # The Parliament fact checks' model since 2026-12-18 (owner), on Mistral's
        # own platform: 2 dev-set runs as precise as DeepSeek V4.1 Flash with a
        # tenth of its query errors. Not in the chat picker.
        id="mistral-5-flash", label="Mistral 5 Flash",
        served_name="",
        provider=HOSTED_PROVIDER,
        tokens_per_second=40, context_tokens=1048576,
        reasoning=True, eval_max_rounds=12, eval_max_tokens=4000,
        reply_max_tokens=32_000, in_chat=False,
        note=_LEAVES_THE_CLUSTER,
    ),
    LocalModel(
        id="glm-5.1", label="GLM 5.1",
        served_name="",
        provider=HOSTED_PROVIDER,
        tokens_per_second=25, context_tokens=131072,
        reasoning=True, eval_max_rounds=12, eval_max_tokens=4000,
        reply_max_tokens=32_000,
        in_chat=False,
        note="Scored worst of these on sticking to figures the tools returned.",
    ),
)

# EuroLLM-9B is deliberately absent, and it was measured rather than
# assumed. It is a fluent multilingual conversationalist — clean answers in
# Portuguese and English at 8.5 tok/s — and it made 0 tool calls out of 20.
# Not "wrong tool", not "sometimes": never.
#
# It has no tool-calling training and its chat template has no tools role,
# so on this platform it cannot search, investigate or navigate. The base
# prompt tells the assistant never to state a figure it did not get from a
# tool call; a model that cannot call tools will not refuse, it will answer
# from memory. Fluent, confident, ungrounded claims about procurement are
# the exact failure this platform exists to fight.
#
# Its context is also 4096 against a ~1300-token system prefix — llama.cpp
# clamps rather than failing, but there is little room left. That is the
# second problem, not the first.

_BY_ID = {m.id: m for m in LOCAL_MODELS}


def anonymous_model_id() -> str:
    """The model a signed-out visitor's chat turn runs on. The request never
    names it: an unauthenticated caller must not be able to choose what answers,
    or pick a dearer model than the one the visitors' cap was sized for.

    ASSIST_ANON_MODEL_ID may name the scripted model where it exists (testing,
    staging, dast) or a model on offer here; anything else is the default. Money
    is bounded by the visitors' daily cap (src/assistant/spending.py), checked
    before the turn starts.
    """
    import os                       # pylint: disable=import-outside-toplevel
    wanted = os.environ.get(ANON_ENV, "").strip().lower()
    return wanted if wanted and is_known(wanted) else HOSTED_DEFAULT_ID


def default_for_people() -> str:
    """What a signed-in user's assistant runs with no choice of their own: the
    deployment's setting if it names something we offer, otherwise the default."""
    import os                       # pylint: disable=import-outside-toplevel
    wanted = os.environ.get(DEFAULT_ENV, "").strip().lower() or HOSTED_DEFAULT_ID
    return wanted if is_known(wanted) else HOSTED_DEFAULT_ID


def resolve(model_id: str | None) -> LocalModel:
    """Map a stored or requested id to a model, falling back to the default.

    Unknown ids fall back rather than raising: a preference can outlive the
    model it names — someone picks one, we retire it — and an assistant
    that refuses to answer because of a stale row is worse than one that
    quietly uses the default.
    """
    return configured(_BY_ID.get((model_id or "").strip().lower(), _BY_ID[DEFAULT_MODEL_ID]))


def configured(model: LocalModel) -> LocalModel:
    """`model` as this deployment serves it. A hosted one gets the provider's
    name for it and its price from HOSTED_LLM_MODELS, or neither where the
    provider does not serve it (and then it is not offered)."""
    if not model.hosted:
        return model
    served = hosted_served_models().get(model.id)
    name, price = served if served else ("", None)
    return cast(LocalModel, replace(model, served_name=name, price_usd=price))


def available(model: LocalModel) -> bool:
    """Whether a turn on `model` can be served here: a local one always, a
    hosted one where the provider is configured and serves it."""
    if not model.hosted:
        return True
    return bool(hosted_key(model.provider) and hosted_base_url(model.provider)
                and model.id in hosted_served_models())


def is_known(model_id: str | None) -> bool:
    """Whether an id is one we offer. Used to reject writes rather than
    silently storing something we will never honour.

    The scripted e2e model counts only where it exists. Anywhere else the id
    is unknown, so it cannot be stored and `resolve` hands back the default
    — a preference row copied from a test environment into production must
    not quietly select a model that is not there.
    """
    wanted = (model_id or "").strip().lower()
    # pylint: disable-next=import-outside-toplevel
    from src.assistant import mock_llm
    if wanted == mock_llm.MOCK_MODEL_ID:
        return mock_llm.enabled()
    model = _BY_ID.get(wanted)
    if model is None:
        return False
    # A hosted model with no key is not on offer here, and storing a
    # preference for one would leave the user selected on a model that cannot
    # answer — the same reason `offered()` hides it. Nor is one taken off the
    # list: a row still naming it moves to the default (`default_for_people`).
    return model.in_chat and available(model)


def hosted_key(provider: str = HOSTED_PROVIDER) -> str:
    """The platform's key for the hosted provider, or "" if none is configured."""
    return _env(KEY_ENV) if provider == HOSTED_PROVIDER else ""


def hosted_key_for(url: str) -> str:
    """The platform's key for the hosted provider that serves `url`, or "" when
    none does. Matched on scheme and host, so a provider's key goes to that
    provider and nowhere else: not to the scripted moderator testing points the
    discussion worker at, not to a llama-server."""
    base = hosted_base_url()
    if base and urlsplit(base)[:2] == urlsplit(url)[:2]:
        return hosted_key()
    return ""


def hosted_base_url(provider: str = HOSTED_PROVIDER) -> str:
    """Where a turn on the hosted provider is sent, without a trailing slash.
    "" when none is configured, which `resolve_route` treats as "not
    available" rather than guessing."""
    return _env(BASE_URL_ENV).rstrip("/") if provider == HOSTED_PROVIDER else ""


def offered() -> tuple[LocalModel, ...]:
    """The models this deployment can actually serve.

    A hosted model with no key configured is a dead option: picking it would
    fail every turn. Environments without the secret — a laptop, a fresh
    namespace — therefore see none, and their turns fail with a message saying
    the model is not configured (`resolve_route`), the same way the scripted
    e2e model appears only where it is configured.
    """
    return tuple(configured(m) for m in LOCAL_MODELS if m.in_chat and available(m))


def as_dicts() -> list[dict]:
    """The list handed to the frontend."""
    return [
        {
            "id": m.id,
            "label": m.label,
            "tokens_per_second": m.tokens_per_second,
            "context_tokens": m.context_tokens,
            "note": m.note.format(provider=hosted_provider_name()) if m.hosted else m.note,
            # The UI shows a different affordance for a model that leaves the
            # cluster; it should not have to parse the label to know.
            "hosted": m.hosted,
        }
        for m in offered()
    ]
