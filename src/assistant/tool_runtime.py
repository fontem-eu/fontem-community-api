# pylint: disable=too-many-arguments,too-many-positional-arguments
# pylint: disable=too-many-locals,too-few-public-methods
# One module per tool surface: schemas, execution and shaping stay together.
# pylint: disable=too-many-lines
"""The assistant's tool surface: schemas, execution, and result shaping.

No model lives here and no loop runs here. Both executors — PydanticAI and
LangGraph — delegate to :class:`ToolRuntime`, so a tool behaves identically
whichever is driving.

This module used to be the third executor: a hand-written Mistral
chat-completions loop with its own tool dispatch, dedup, stall detection and
forced continuation. That loop is gone. It was the only path carrying forced
continuation on a stalled chain, which is a real capability lost — recorded
here rather than in a changelog nobody reads, because the frameworks do not
reproduce it and a turn that gives up mid-plan now simply gives up.

What stayed is everything that was never the framework's business:

  * ``investigate_entity`` — the canonical entity-detail tool. One call
    returns label + props + contracts + graph neighbourhood, and it resolves
    the label by NAME rather than status code, because fontem-api answers
    /companies/<anything> and /authorities/<anything> with a 200 skeleton.
  * ``search_entities`` and ``propose_edit``.
  * The legacy narrow getters (``get_company`` / ``get_authority`` /
    ``get_contracts`` / ``explore_graph``) stay implemented in
    :py:meth:`execute_tool` so old saved conversations keep replaying, but
    they are NOT advertised in :data:`_TOOLS` — the model only sees the
    canonical surface.
  * The current date, appended to the system prompt every turn, so the model
    can tell whether a date a tool returned is past or future.
  * The per-turn entity-name cache that turns ids into readable labels in
    the ``status`` events the panel renders.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

from src.assistant import (calc_tools, doc_edit, doc_ops, doc_tools, generated_tools, html_doc,
                           legacy_tools, probe_tools)
from src.assistant.freshness import _format_freshness_summary

from src.assistant import (
    local_models, mock_llm, navigation, studio_tools, tool_budget, tool_trace,
)
from src.assistant.entities import (
    _build_summary, _capture_names, compact_wikidata, entity_name,
    slim_contract, slim_graph, slim_props,
)
from src.ask import harness, review
from src.services import audit_context, studio_validation


# ── Tool schemas (OpenAI / Mistral function-calling format) ────────────
#
# Names keep the ``mcp__gmr__`` prefix on purpose: the frontend looks
# for that prefix when deciding whether to render a proposal card.
_TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "mcp__gmr__search_entities",
            "description": (
                "Finds companies, authorities, persons and lobbyists by "
                "name, ticker or keyword. Returns up to `limit` matches "
                "across all entity types, each with its id, name, country "
                "and label. The graph contains duplicate entities — country "
                "subsidiaries, spelling and punctuation variants — so "
                "several results may be the same organisation."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"},
                    "limit": {"type": "integer", "description": "Max results (default 5)"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mcp__gmr__investigate_entity",
            "description": (
                "Returns everything held about one entity: its properties, "
                "its EU procurement contracts and its graph neighbourhood. "
                "Works for Companies, Authorities, Lobbyists and Persons — "
                "it dispatches by label internally, so the caller does not "
                "need to know which type an id belongs to. The response "
                "carries a `summary` field holding a short prose précis."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "entity_id": {
                        "type": "string",
                        "description": "GMR UUID returned by search_entities",
                    },
                    "depth": {
                        "type": "integer",
                        "description": (
                            "Graph hops (1-3). Default 1 — usually plenty. "
                            "Bump only when the user explicitly asks about "
                            "second-degree connections."
                        ),
                    },
                    "contract_limit": {
                        "type": "integer",
                        "description": "Max contracts to include (default 20).",
                    },
                },
                "required": ["entity_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mcp__gmr__find_paths",
            "description": (
                "Find shortest paths between two entities. Use it to "
                "surface the intermediary — the shared owner, common "
                "supplier or lobbyist sitting between two parties who "
                "appear unconnected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "from_id": {"type": "string"},
                    "to_id": {"type": "string"},
                },
                "required": ["from_id", "to_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mcp__gmr__propose_edit",
            "description": (
                "Proposes an edit to the user's report. Renders as an "
                "Apply/Reject card in the panel; the tool does not mutate "
                "the document itself. Actions: insert_content appends HTML "
                "to the document, insert_widget inserts an interactive "
                "widget node, update_title and update_abstract replace "
                "those fields. Proposals sharing a `group_id` render as one "
                "card the user accepts or rejects as a unit."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        # Pinned in PROPOSE_EDIT_ACTIONS below so the
                        # parity test in tests/unit/assistant/
                        # test_propose_edit_schema.py can cross-check
                        # against the JS-side ASSISTANT_ADVERTISED_ACTIONS.
                        # If you add or remove an action here, update
                        # both PROPOSE_EDIT_ACTIONS *and* useEditProposals.js.
                        "enum": [
                            "insert_content",
                            "insert_widget",
                            "update_title",
                            "update_abstract",
                        ],
                    },
                    "content": {"type": "string", "description": "HTML content"},
                    "title": {"type": "string"},
                    "abstract": {"type": "string"},
                    "widget_type": {
                        "type": "string",
                        "enum": ["graph_explorer", "contracts_table", "entity_profile"],
                    },
                    "entityId": {"type": "string"},
                    "depth": {"type": "integer"},
                    "group_id": {
                        "type": "string",
                        "description": (
                            "Optional. Proposals sharing the same group_id "
                            "render as a single review card."
                        ),
                    },
                },
                "required": ["action"],
            },
        },
    },
]

PROPOSAL_TOOL_ACTIONS = doc_tools.PROPOSAL_TOOL_ACTIONS
WIDGET_TYPES = doc_tools.WIDGET_TYPES

_TOOLS.extend(doc_tools.DOC_TOOLS)
_TOOLS.extend(probe_tools.PROBE_TOOLS)
_TOOLS.extend(calc_tools.CALC_TOOLS)




# Canonical action enum for the propose_edit tool. Pinned for the
# schema-parity test (Python ↔ JS) and exposed so callers don't have
# to walk the _TOOLS structure to find it.
PROPOSE_EDIT_ACTIONS = (
    "insert_content",
    "insert_widget",
    "update_title",
    "update_abstract",
)
# Legacy actions accepted from old chat history but no longer
# advertised to the model. The frontend keeps them as aliases for
# `insert_content` (see useEditProposals.js).
PROPOSE_EDIT_LEGACY_ACTIONS = ("add_section", "update_section")


_TOOL_LABELS = {
    "mcp__gmr__search_entities": "Searching entities",
    "mcp__gmr__investigate_entity": "Investigating",
    "mcp__gmr__find_paths": "Finding connections",
    "mcp__gmr__propose_edit": "Proposing report edit",
    "mcp__gmr__read_document": "Reading the story",
    "mcp__gmr__list_stories": "Listing stories",
    "mcp__gmr__create_story": "Creating a story",
    "mcp__gmr__set_title": "Setting the title",
    "mcp__gmr__set_abstract": "Setting the abstract",
    "mcp__gmr__replace_body": "Writing the story",
    "mcp__gmr__replace_part": "Editing a passage",
    "mcp__gmr__insert_widget": "Adding a widget",
    "mcp__gmr__insert_studio_plot": "Adding a chart",
    "mcp__gmr__studio_propose_query": "Proposing a query",
    "mcp__gmr__query_graph": "Probing the data store",
    "mcp__gmr__calculate": "Calculating",
    "mcp__gmr__ask_record_claims": "Noting what the data shows for each claim",
    "mcp__gmr__ask_log_gap": "Noting missing data",
    "mcp__gmr__ask_add_chart": "Drawing the chart",
    # Legacy tools — still implemented for old conversations, but no
    # longer advertised in _TOOLS.
    "mcp__gmr__get_company": "Looking up company",
    "mcp__gmr__get_authority": "Looking up authority",
    "mcp__gmr__get_contracts": "Fetching contracts",
    "mcp__gmr__explore_graph": "Exploring graph",
}


# Default Mistral endpoint. Overridable for tests / self-hosted gateways.
_MISTRAL_URL = "https://api.mistral.ai/v1/chat/completions"
_DEFAULT_MODEL = "mistral-small-latest"

#: Provider id for the built-in model. Deliberately not a vendor name:
#: which weights we host is an operational detail, and users should not
#: have to re-pick a provider when it changes.
LOCAL_PROVIDER = "local"

#: Where a bring-your-own-key turn is sent, per provider.
#:
#: The hand-written loop that used to live in this module sent EVERY
#: provider's key to Mistral's URL, so an OpenAI key could only ever come
#: back 401. Both of these speak the OpenAI chat-completions protocol at
#: these bases, so routing them correctly costs one dict. Anthropic is
#: absent deliberately: it is offered in the UI but does not speak this
#: protocol, and the executors reject it with a legible message rather than
#: sending a key somewhere it cannot work.
PROVIDER_BASE_URLS = {
    "mistral": "https://api.mistral.ai/v1",
    "openai": "https://api.openai.com/v1",
}


@dataclass(frozen=True)
class Route:
    """Where one turn is sent, and on whose key."""

    base_url: str
    api_key: str
    model: str
    local: bool
    timeout: float


def _callers_own_provider(cred: dict, provider: str, key: str,
                          default_model: str) -> tuple[Route | None, str]:
    """Their key, their provider, their bill."""
    base = PROVIDER_BASE_URLS.get(provider)
    if base is None:
        return None, (
            f"provider {provider!r} is not supported by this engine; "
            "remove the key to use the built-in model"
        )
    # A hosted provider answers in seconds; the local one generates on CPU and
    # legitimately takes minutes, which is why the timeouts differ by an order
    # of magnitude.
    return Route(base, key, cred.get("model") or default_model,
                 local=False, timeout=120.0), ""


def _mock_selected(local_model_id: str | None, mock_url: str) -> bool:
    """Whether the scripted e2e model is both asked for and available.

    Requires the flag AND a URL, so a half-configured environment falls
    through to the real models rather than to a dead address.
    """
    return bool(
        (local_model_id or "").strip().lower() == mock_llm.MOCK_MODEL_ID
        and mock_url and mock_llm.enabled()
    )


def _platform_hosted(chosen) -> Route | None:
    """A built-in hosted model the platform pays for, if it is configured.

    Both a key and a base URL are required. A model naming a provider we have
    no base URL for must fall through to the local server, not be sent to
    whichever provider happens to be first in the table.
    """
    if not chosen.hosted:
        return None
    platform_key = local_models.hosted_key(chosen.provider)
    base = local_models.hosted_base_url(chosen.provider)
    chosen = local_models.configured(chosen)
    if not (platform_key and base and chosen.served_name):
        return None
    # Our key, our bill, and the same timeout gap as any hosted provider.
    return Route(base, platform_key, chosen.served_name,
                 local=False, timeout=120.0)


def _cluster_local(local_url: str, chosen) -> Route:
    """The cluster-local server. No key: it must never be handed a secret.

    Only a model with no provider gets here; a hosted one without its key is
    refused in `resolve_route` rather than sent to llama-server, which has
    never heard of a provider's model name. None is offered today (the last
    local model left the assistant on 2026-11-17), so this is the path a local
    entry would take if one came back.
    """
    return Route(local_url.rstrip("/") + "/v1", "", chosen.served_name,
                 local=True, timeout=300.0)


def resolve_route(
    cred: dict | None,
    *,
    local_url: str,
    local_model_id: str | None,
    default_model: str,
    mock_url: str = "",
) -> tuple[Route | None, str]:
    """Pick the endpoint for a turn. Returns (route, error) — one or the other.

    This is the piece worth testing directly: it decides whether a request
    carries a user's secret to a third party or stays inside the cluster.
    Getting it wrong is not a visible bug, it is a leak.

    Order, and it is the whole contract:
      1. The caller supplied a key for a hosted provider — spend theirs.
      2. The scripted e2e model, which stands in for the cluster-local one.
      3. A built-in hosted model the platform pays for — or, when its key is
         not configured here, an error saying so.
      4. The cluster-local server, with NO key attached, for a model with no
         provider (none is offered since 2026-11-17).
      5. None of those — an error the caller can render, not an exception
         mid-stream.

    Steps 2 and 3 sit after the credential branch, never before it. Ahead of
    it, a user with their own provider key whose stored id happened to match
    would have their turn answered by something other than the provider they
    are paying for; a test says so.
    """
    cred = cred or {}
    provider = (cred.get("provider") or "").strip().lower()
    key = cred.get("api_key") or ""

    if provider and provider != LOCAL_PROVIDER and key:
        return _callers_own_provider(cred, provider, key, default_model)

    if _mock_selected(local_model_id, mock_url):
        return Route(mock_url.rstrip("/") + "/v1", "", mock_llm.MOCK_MODEL_ID,
                     local=True, timeout=60.0), ""

    # `resolve` falls back to the default for unknown ids. A hosted model with no
    # key here is not configured in this environment: say so, rather than send
    # a provider's model name to llama-server, which used to stand in for it
    # with the 1.7B and now has nothing to stand in with.
    chosen = local_models.resolve(local_model_id)
    hosted = _platform_hosted(chosen)
    if hosted is not None:
        return hosted, ""
    if chosen.hosted:
        return None, (f"the assistant's model ({chosen.label}) is not configured "
                      "here: no key for its provider")

    if local_url:
        return _cluster_local(local_url, chosen), ""

    return None, "no model is available: set LOCAL_LLM_URL or supply a key"


#: Cluster-internal service address. Plain http on purpose: this never
#: leaves the cluster, the hop is inside the service mesh, and there is no
#: TLS terminator in front of it to speak to.
_DEFAULT_GMR_API = "http://fontem-api"
# Bumped 5 → 10. Five is too tight for "investigate this multi-subsidiary
# corporate group" prompts; ten is enough for most real questions and is
# still capped well below the model's own context budget.
_MAX_TOOL_ITERATIONS = 10

#: How many times a single turn may be pushed onward after the model
#: stops mid-investigation. Measured on Qwen3-4B: handed search results
#: and asked to continue, it chains to investigate_entity of its own
#: accord 5 times in 21. With tool_choice="required" it does so 18 times
#: in 21. Prompting did not move the unforced number at all.
_MAX_FORCED_CONTINUATIONS = 2

#: Tools that only yield names and ids. Stopping straight after one of
#: these means the model has nothing concrete to cite yet.
_SHALLOW_TOOLS = frozenset({"mcp__gmr__search_entities"})


def _tool_names() -> frozenset[str]:
    """Names of every registered tool, for spotting announced-but-unmade
    calls. Derived rather than hardcoded so a new tool cannot silently
    fall outside the check."""
    out = {t["function"]["name"] for t in _TOOLS if "function" in t}
    out.add(navigation.NAVIGATE_TOOL_NAME)
    return frozenset(out)


_TOOL_NAMES = _tool_names()
# Cap how many proposals one chat turn can emit before we tell the user
# "I proposed N edits — review them in order". Stays out of the way for
# small reports, surfaces a checklist for big ones.
_PROPOSAL_BUDGET_DISCLOSE = 8
# How long to cache the per-source freshness summary in memory. The
# ETL loaders update :DataSource markers at most once a day for the
# most-frequent sources; a 5-minute cache keeps the assistant from
# hammering /data-quality/source-freshness on every chat turn while
# still picking up new loader runs within the same session.
_FRESHNESS_TTL_SECONDS = 300
# Hard timeout on the freshness fetch — this call sits on the user's
# critical path (we wait for it before sending the first model
# request), so we'd rather show "freshness: unavailable" than make
# the user stare at a spinner because the data-quality endpoint is
# slow.
_FRESHNESS_FETCH_TIMEOUT = 5.0


def _turn_tools(nav_routes: list, has_editor: bool) -> list[dict]:
    """The tool surface for one turn, scoped to the user's context.

    navigate goes FIRST, and that is load bearing rather than cosmetic.

    Appending it made qwen3-4b stop calling it entirely. Same five tools,
    same prompt, same model, measured on the eval fixture: navigate last ->
    0 tool calls on "where do I see the maps?"; navigate first -> it calls
    it. The model was not confused about the destination either — with
    navigate last it answered "you can see them on the /map page", having
    matched the route description correctly, then returned prose in 4.8s
    instead of the 14.3s a tool-calling turn takes. It settled on text
    almost immediately rather than deliberating and declining.

    Larger models are less position-sensitive (qwen3-8b scored 100% either
    way), which is exactly why this went unnoticed: it looks like a small
    model being incapable rather than an array being built in the wrong
    order. There is no error, no warning — navigation just quietly stops.
    """
    # One definition of what is offered, shared with the framework engines
    # via engine_tools.OFFERED_BUILTINS. _TOOLS stays the full set — the
    # executor still serves saved conversations that call find_paths and the
    # retired getters — but the model is shown the short list.
    # pylint: disable=import-outside-toplevel
    from src.assistant.engine_tools import OFFERED_BUILTINS
    offered = [t for t in _TOOLS if t["function"]["name"] in OFFERED_BUILTINS]
    tools = list(navigation.scope_tools(offered, has_editor=has_editor))
    tools = tools + list(studio_tools.STUDIO_TOOLS)
    if nav_routes:
        return [navigation.navigate_tool_schema()] + tools
    return tools


#: Hybrid-search `type` -> the collection and id field the assistant's
#: consumers expect. `eu_lobbying` and `lobbyist` both land in lobbyists:
#: the search store types the register, the tool surface types the thing.
_SEARCH_COLLECTIONS = {
    "company": ("companies", "gmr_id"),
    "authority": ("authorities", "authority_id"),
    "person": ("persons", "person_id"),
    "lobbyist": ("lobbyists", "tr_id"),
    "eu_lobbying": ("lobbyists", "tr_id"),
}


def _group_hybrid_results(payload: dict) -> dict:
    """`/search/results` rows regrouped into the shape the tools expect.

    The hybrid store answers one flat ranked list of
    ``{type, id, title, subtitle, country, ...}``; every consumer here --
    `_capture_names`, the status line, the model's own reading -- expects
    ``{companies: [...], authorities: [...], ...}`` with `name` and a
    per-kind id field. Rank order is preserved inside each collection.
    """
    grouped: dict = {k: [] for k in ("companies", "authorities",
                                     "persons", "lobbyists")}
    for row in payload.get("results") or []:
        if not isinstance(row, dict):
            continue
        mapped = _SEARCH_COLLECTIONS.get(row.get("type") or "")
        if not mapped:
            continue                     # contracts, disclosures: not entities
        collection, id_field = mapped
        grouped[collection].append({
            id_field: row.get("id"),
            "name": row.get("title"),
            "country": row.get("country") or row.get("subtitle"),
        })
    return grouped


@dataclass(frozen=True)
class ToolTurnContext:
    """Per-turn extras the tool closures need, bundled.

    One object instead of four trailing parameters (Sonar S107, and the
    lists were only growing): the audit context, the open document's ops,
    the allowed-tool restriction for anonymous turns, and the lock that
    serializes every DB-touching dispatch — concurrent tool calls share
    the request-scoped AsyncSession, which corrupts its own state under
    concurrency (the 2026-08-28 production stream death).
    """

    audit: object | None = None
    doc: object | None = None
    allowed: frozenset | None = None
    turn_lock: object | None = None
    #: {project_id, query_id, lang} of the query open in the Data Studio
    #: editor, or None. The Studio's own `doc`: what propose_query targets
    #: and what update_query must keep its hands off.
    studio_editor: dict | None = None
    #: The message the turn answers: what a fact check's verdict review
    #: reads the claim, its date and its setting from (src/ask/review.py).
    message: str = ""


#: Hard ceiling on one tool call, whatever it is doing. Two reasons this
#: is not optional: fontem-api's own query paths already bound themselves
#: at 8s, but a tool can also hang on a dead upstream (the ESMA-proxy
#: outage produced exactly that shape) — and since 2026-08-28 every
#: DB-touching dispatch serializes on the per-turn lock, so ONE hung call
#: would freeze the entire turn: every later tool, the tool-row
#: persistence, the stream. A timed-out call becomes an error result the
#: model can read and route around; the turn keeps moving.
TOOL_CALL_TIMEOUT_S = 30.0


def _sse(event: str, data: dict) -> str:
    """Serialize an SSE event block (one per ``yield``)."""
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def _tool_detail(name: str, args: dict, name_cache: dict[str, str]) -> str:
    """Build a human-readable status detail for a tool invocation.

    Substitutes UUIDs for entity names when the per-turn `name_cache`
    has them, so the user sees "Investigating: Metro Mondego, S. A."
    instead of a UUID."""
    label = _TOOL_LABELS.get(name, name)
    subject = _tool_subject(args, name_cache)
    return f'{label}: "{subject}"' if subject else label


def _tool_subject(args: dict, name_cache: dict[str, str]) -> str:
    """What a call is about: its query or entity, by name when known."""
    raw = (
        args.get("query")
        or args.get("entity_id")
        or args.get("gmr_id")
        or args.get("from_id")
        or ""
    )
    return name_cache.get(raw, raw) if raw else ''


def _system_prompt_with_today(base: str) -> str:
    """Append a single line giving the model today's date so it can
    reason about whether a tool-returned date is past or future."""
    today = datetime.now(timezone.utc).date().isoformat()
    if not base:
        return f"Today's date is {today}."
    return f"{base.rstrip()}\n\nToday's date is {today}."


def _calls_so_far(traced: list | None) -> int:
    """How many calls this turn has recorded. `traced` is None when nothing
    is tracing, and `len(traced or [])` at the call site cost more than it
    looked: Sonar counts each `or` toward cognitive complexity, and three of
    them took `_dispatch_inner` from under the threshold to 17 over it.
    """
    return len(traced) if traced else 0


def _record_call(traced: list | None, call_id: str, name: str, args: dict,
                 result: str, started: float, raw_len: int) -> None:
    """Queue the trace for this call. The closures cannot yield; this rides
    along and the stream loop emits it."""
    if traced is None:
        return
    traced.append(tool_trace.trace(
        name, args, result, time.time() - started,
        raw_len=raw_len or None, call_id=call_id,
    ))


def _proposal_refusal(args: dict, studio_editor: dict | None) -> dict | None:
    """Why a query proposal cannot be drawn, before the engine is asked.

    Each reason is a sentence the model can act on, and the ids are
    checked against the OPEN query rather than the project: a diff can only
    land in the editor that is showing the text it was computed against.
    """
    if not studio_editor:
        return {
            "error": "no query is open in the Data Studio editor",
            "hint": "the user has to open a query before its text can be "
                    "proposed; studio_update_query changes saved queries "
                    "directly",
        }
    project_id = str(args.get("project_id") or "").strip()
    query_id = str(args.get("query_id") or "").strip()
    if (project_id != studio_editor.get("project_id")
            or query_id != studio_editor.get("query_id")):
        return {
            "error": "only the open query can be proposed: the editor has "
                     f"query {studio_editor.get('query_id')!r} of project "
                     f"{studio_editor.get('project_id')!r}",
            "hint": "use those ids, or studio_update_query for a query that "
                    "is not open",
        }
    query = str(args.get("query") or "")
    if not query.strip():
        return {"error": "the query is empty"}
    if len(query) > studio_tools.MAX_QUERY_CHARS:
        return {"error": "the query is too long (max "
                         f"{studio_tools.MAX_QUERY_CHARS} characters)"}
    if not str(args.get("explanation") or "").strip():
        return {"error": "explanation is required"}
    return _lang_refusal(args)


def _lang_refusal(args: dict) -> dict | None:
    """A language the Studio has no engine for, named back to the model."""
    lang = str(args.get("lang") or "").strip().lower()
    if lang and lang not in studio_tools.QUERY_LANGS:
        return {"error": f"unknown query language {lang!r}; use one of "
                         f"{', '.join(studio_tools.QUERY_LANGS)}"}
    return None


def _proposal_lang(args: dict, studio_editor: dict) -> str:
    """The language a proposal is checked and applied in.

    The model's choice when it made one: which store answers the question
    is its decision — legislation lives in Virtuoso, contracts in Neo4j —
    and the user asked in words, not in a query language. The open query's
    language otherwise.
    """
    return (str(args.get("lang") or "").strip().lower()
            or str(studio_editor.get("lang") or "").strip().lower())


def _targets_open_query_text(name: str, args: dict,
                             studio_editor: dict | None) -> bool:
    """Whether a call is update_query rewriting the text under the user's
    cursor. False when nothing is open, when the call addresses another
    query, or when it changes only the name or the language."""
    if name != "mcp__gmr__studio_update_query" or not studio_editor:
        return False
    if str(args.get("query_id") or "").strip() != studio_editor.get("query_id"):
        return False
    return args.get("query") is not None


async def _document_is_readable(doc, story_id=None) -> bool:
    """Whether the conversation's document can be read at all.

    The order-independent half of the blind-rewrite guard: parallel tool
    calls make "did it read first?" unreliable, but "is there a document
    to rewrite?" is a fact that does not depend on which call won a race.
    """
    if doc is None:
        return False
    try:
        body = json.loads(await doc.read(story_id))
    except (TypeError, ValueError, AttributeError):
        return False
    return isinstance(body, dict) and not body.get("error")


async def _answer_doc_edit(doc, name: str, args: dict) -> str:
    """find_in_document and replace_part, against the stored document.

    Both refuse rather than guess when there is nothing to read: an edit
    computed against a document we could not load is an edit against
    nothing, and the model can act on a sentence saying so.
    """
    if doc is None:
        return json.dumps({"error": "no document is open in this conversation"})
    content = await doc.content(args.get("story_id"))
    if content is None:
        return json.dumps({
            "error": "cannot read this story" if doc.target(args.get("story_id"))
                     else doc_ops.NO_OPEN_STORY,
            "hint": "pass a story_id from list_stories"})
    if name == "mcp__gmr__find_in_document":
        return json.dumps(
            doc_edit.find(content, str(args.get("substring") or "")))
    return _replace_part_result(content, args)


async def _resolve_at_block(doc, name: str, args: dict) -> int | None:
    """The model's `at_char` as an editor block index, or None.

    None means "append", which is what every insert did before positions
    existed. A non-numeric at_char is the model's mistake and is treated
    as absent: losing the widget over a bad coordinate is a worse answer
    than putting it at the end.
    """
    if name not in ("mcp__gmr__insert_widget", "mcp__gmr__insert_studio_plot"):
        return None
    if args.get("after_text"):
        # One instruction per card. `after_text` is resolved where the edit
        # is applied, against the article as it then stands; resolving
        # at_char here as well would put a second, staler position on the
        # same card and leave the applier to arbitrate.
        return None
    if args.get("at_char") is None or doc is None:
        return None
    content = await doc.content(args.get("story_id"))
    if content is None:
        return None
    try:
        return doc_edit.block_index_at(content, int(args["at_char"]))
    except (TypeError, ValueError):
        return None


def _with_at_block(result: str, at_block: int | None) -> str:
    """Carry the resolved position back on a successful proposal."""
    if at_block is None:
        return result
    try:
        payload = json.loads(result)
    except (ValueError, TypeError):
        return result
    if not isinstance(payload, dict) or payload.get("error"):
        return result
    payload["at_block"] = at_block
    return json.dumps(payload)


def _replace_part_result(content, args: dict) -> str:
    """Compute the revised body for a replace_part call.

    The card is drawn from the tool CALL, but a card carrying
    `start/end/new_text` would leave the browser to redo this arithmetic
    against an editor buffer that may have moved since the model measured
    it. So the whole revised document rides back in the RESULT — the same
    thing insert_studio_plot does with its recipe, and for the same
    reason: what the user sees proposed is what was validated.
    """
    try:
        start, end = int(args.get("start")), int(args.get("end"))
    except (TypeError, ValueError):
        return json.dumps({
            "error": "start and end must be integers, as returned by "
                     "find_in_document",
        })
    revised = doc_edit.replace_span(
        content, start, end, str(args.get("new_text") or ""))
    if "error" in revised:
        return json.dumps(revised)
    return json.dumps({
        "proposed": True,
        "action": doc_tools.PROPOSAL_TOOL_ACTIONS["mcp__gmr__replace_part"],
        # The editor applies this directly. JSON, not HTML: a Studio plot
        # already in the article has data_params/ui_params objects that do
        # not survive an HTML round trip, and an edit to the prose around
        # a chart must not delete the chart.
        "content_json": revised,
        "body_text": doc_edit.body_text(revised),
    })


async def _write_field(doc, name: str, args: dict) -> str:
    """A saved set_title, set_abstract or replace_body."""
    field = doc_tools.FIELD_PROPOSALS[name]
    value = str(args.get(field) or "")
    if not value.strip():
        return json.dumps({"error": f"{field} is required and was empty"})
    story = args.get("story_id")
    if name == "mcp__gmr__set_title":
        return await doc.set_meta(story, title=value)
    if name == "mcp__gmr__set_abstract":
        return await doc.set_meta(story, abstract=value)
    return await doc.write(story, lambda current: _rewritten(current, value))


#: The story verbs that read, list or create rather than edit.
_STORY_READS = ("mcp__gmr__read_document", "mcp__gmr__list_stories",
                "mcp__gmr__create_story")


async def _read_story(doc, name: str, args: dict) -> str:
    """read_document, list_stories and create_story, against the turn's DocOps.

    Without a story_id a read means the one OPEN in the editor -- not the
    report this conversation is about, which is what pointed the tools at a
    deleted story in production. See _document_under_edit in service.py.
    """
    if doc is None:
        return json.dumps({"error": "no document is open in this conversation"
                           if name == "mcp__gmr__read_document"
                           else "stories are not available on this turn"})
    if name == "mcp__gmr__read_document":
        return await doc.read(args.get("story_id"))
    if name == "mcp__gmr__list_stories":
        return await doc.list_stories(args.get("query") or "", args.get("limit") or 20)
    return await doc.create_story(args.get("title") or "", args.get("abstract") or "")


def _rewritten(current, html: str):
    """A saved replace_body: the new HTML as blocks, charts carried over.

    A marker naming a chart the story has keeps it, wherever the new text
    puts it; one naming a chart it has not got becomes a placeholder for
    insert_studio_plot to fill (doc_edit.insert_block).
    """
    blocks = html_doc.blocks_from_html(html)
    if not blocks:
        return {"error": "the new body has no text in it"}
    return doc_edit.with_blocks(
        current, doc_edit.restore_widgets(blocks, current, keep_unresolved=True))


def _spliced(current, start: int, end: int, new_text: str):
    """A saved replace_part, with any markers in the new text resolved the
    way a whole-body rewrite resolves them."""
    revised = doc_edit.replace_span(current, start, end, new_text)
    if "error" in revised:
        return revised
    return doc_edit.with_blocks(revised, doc_edit.restore_widgets(
        doc_edit.blocks_of(revised), current, keep_unresolved=True))


def _has_read_document(traced: list | None, story: str | None = None) -> bool:
    """Whether this turn has actually seen the document.

    A failed read does not count: the point is that the model has the
    text in front of it, not that it went through the motions. Nor does a
    read of a different story, now that the tools reach more than one.
    """
    for entry in traced or []:
        if entry.get("tool") != "mcp__gmr__read_document":
            continue
        try:
            body = json.loads(entry.get("result") or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(body, dict) or body.get("error"):
            continue
        read = body.get("story_id") or body.get("report_id")
        if story is None or read is None or read == story:
            return True
    return False


#: The edit verbs. On a story that is not a card's (see DocOps.proposes)
#: each one is saved by `_write_story` instead of proposed.
STORY_WRITE_TOOLS = frozenset({
    "mcp__gmr__set_title", "mcp__gmr__set_abstract", "mcp__gmr__replace_body",
    "mcp__gmr__replace_part", "mcp__gmr__insert_widget",
    "mcp__gmr__insert_studio_plot",
})


def tool_use_status(name: str, args: dict, name_cache: dict, start: float,
                    doc=None) -> dict:
    """The `tool_use` status for one call, with the card it proposes, if any.

    Both engines announce calls through this. The card is drawn from this
    event, before the call has run, so whether there IS a card is decided
    here: an edit that will be saved straight to a story gets none. Drawing
    one anyway left an Apply button that would apply the edit to whichever
    story the user had open -- not necessarily the one it was written for.
    """
    status = {
        "phase": "tool_use", "tool": name,
        "detail": _tool_detail(name, args, name_cache),
        "elapsed": round(time.time() - start, 1),
    }
    # What the step is about, on its own: the web names the step in the
    # reader's language from `tool` and shows this beside it.
    subject = _tool_subject(args, name_cache)
    if subject:
        status["subject"] = subject
    saved = (doc is not None and name in STORY_WRITE_TOOLS
             and not doc.proposes(args.get("story_id")))
    if name == "mcp__gmr__propose_edit":
        status["proposal"] = args
    elif name in PROPOSAL_TOOL_ACTIONS and not saved:
        # The split tools carry the action in their NAME; the card
        # renderer still dispatches on an `action` field, so it is
        # restored here.
        status["proposal"] = {**args, "action": PROPOSAL_TOOL_ACTIONS[name]}
    elif name in studio_tools.STUDIO_ACTIONS:
        status["studio_action"] = {"action": name, "args": args}
    return status


#: What a look-up says when the service gave back nothing at all. It happens when
#: the service is restarting: the mesh answers for it with an empty body. Passed on
#: as it was, the model read an empty result as "nothing found", and was told it
#: had been saved to a file (ASSIST-27, promote 2937, a pod killed by chaos-pod-kill).
EMPTY_RESULT = json.dumps({"error": "this look-up came back empty, so nothing is known from "
                                    "it: the service may be restarting. Try again, or say "
                                    "it could not be checked"})


class ToolRuntime:
    """Executes the assistant's tools. Owns no loop and talks to no model.

    Both executors delegate here, so a tool behaves identically whichever
    one is driving: same schemas, same fontem-api calls, same result
    shapes, same 200-skeleton trap avoided in exactly one place.

    This is what remains of the hand-written provider loop that used to
    live in this module — the loop went, the tool surface stayed, because
    the tools were never the framework's business.
    """

    def __init__(
        self,
        gmr_api_url: str = _DEFAULT_GMR_API,
        timeout: float = 120.0,
        client_factory=None,
    ) -> None:
        self._gmr_api_url = gmr_api_url.rstrip("/")
        self._client_factory = client_factory or (
            lambda: httpx.AsyncClient(timeout=timeout)
        )
        # In-memory freshness cache: (cached_at_unix, summary_str).
        # Keyed nowhere — one client instance only ever talks to one
        # fontem-api, and the cache lives on the instance.
        self._freshness_cache: tuple[float, str] | None = None
        # What the platform holds, generated from its own registries. Same
        # best-effort contract as the coverage block above.
        # Tool schemas derived from the API's own spec. Loaded once per
        # process: the spec changes only on deploy, and a deploy makes a
        # new pod.
        self._generated: list[dict] | None = None
        # Who reviews a fact check's green or red verdict (src/ask/review.py):
        # made per record, so it reads the provider's configuration then.
        self._reviewer = review.VerdictReviewer

    async def _get_generated_tools(self, client: httpx.AsyncClient) -> list[dict]:
        """Schemas for endpoints marked x-agent-tool. Empty on any failure."""
        if self._generated is None:
            self._generated = await generated_tools.fetch_tools(
                client, self._gmr_api_url)
        return self._generated

    async def _execute_generated(self, client: httpx.AsyncClient, name: str,
                                 args: dict) -> str:
        """Delegate to the shared executor, which needs no client state."""
        return await generated_tools.execute(
            client, self._gmr_api_url, self._generated or [], (name, args))

    async def _get_freshness_summary(self, client: httpx.AsyncClient) -> str:
        """Return the formatted source-freshness block for system prompt
        injection, fetching from the data-quality API or returning the
        cached value when warm.

        Best-effort: a fetch failure logs nothing back to the user and
        returns ``""`` so the model just doesn't get a coverage block
        for this turn. Better to ship a useful answer with one less
        sentence than to fail because monitoring metadata wasn't
        available.
        """
        now = time.monotonic()
        if (
            self._freshness_cache is not None
            and now - self._freshness_cache[0] < _FRESHNESS_TTL_SECONDS
        ):
            return self._freshness_cache[1]
        try:
            resp = await client.get(
                f"{self._gmr_api_url}/data-quality/freshness",
                timeout=_FRESHNESS_FETCH_TIMEOUT,
            )
            resp.raise_for_status()
            payload = resp.json()
            summary = _format_freshness_summary(payload.get("sources") or [])
        except (httpx.HTTPError, ValueError):
            summary = ""
        self._freshness_cache = (now, summary)
        return summary

    async def dispatch(
        self, client, name: str, args: dict, *,
        studio, nav_routes: list, pending_nav: list,
        budget: list[int], name_cache: dict,
        traced: list | None = None, audit=None,
        allowed: frozenset[str] | None = None,
        doc=None, studio_editor: dict | None = None, message: str = "",
    ) -> tuple[str, int]:
        """Run one tool call. Returns (what the model sees, raw result length).

        Every call gets an id, minted here because here is the one place
        that sees the call before it runs. It goes three ways: into the
        `tool_result` event the panel renders, into the conversation row the
        service persists, and into whatever the tool writes while it runs —
        so an activity entry can name the exact call that caused it.

        Both executors call this, so a tool behaves identically whichever is
        driving — and the three special cases below stop being copy-pasted
        into two closures that then drift.

        A raw length of 0 means "nothing came back from fontem-api": the
        Studio and navigate paths answer locally and are not worth a trace
        bubble.
        """
        started = time.time()
        call_id = uuid.uuid4().hex
        # A second lock on the same door. `turn_tool_specs` already withholds
        # everything but navigate from a signed-out caller, so a well-behaved
        # turn never arrives here with anything else — but the spec list is
        # built partly from tools fetched over HTTP from fontem-api at turn
        # time, and "the model was only offered safe tools" is an argument
        # about a prompt, not a guarantee about execution. This is the
        # guarantee, and it sits ahead of every dispatch branch below so no
        # later reordering can get in front of it.
        if allowed is not None and name not in allowed:
            out = json.dumps({
                "error": f"{name} is not available to signed-out visitors",
                "hint": "sign in to use this tool",
            })
            _record_call(traced, call_id, name, args, out, started, 0)
            return out, 0
        # A whole-document rewrite requires having read the document.
        #
        # The model has proposed one against a document it was told it
        # could not read (prod, 2026-08-30): the read failed, and it
        # invented a replacement anyway, which the user then applied over
        # their own work. A rewrite is the one edit that destroys
        # everything it does not reproduce, so it is the one that must
        # not be written blind.
        story = doc.target(args.get("story_id")) if doc is not None else None
        if (name == "mcp__gmr__replace_body"
                and not _has_read_document(traced, story)):
            # Not in this turn's trace — but a model may issue the read and
            # the rewrite in ONE parallel batch, and then the rewrite can
            # reach here before the read has been recorded. Refusing on
            # that would punish the correct behaviour, so fall back to the
            # thing actually being protected: a document that cannot be
            # read cannot be rewritten. That is the prod failure verbatim —
            # read_document answered "not found" and the model proposed a
            # full replacement anyway.
            if not await _document_is_readable(doc, args.get("story_id")):
                out = json.dumps({
                    "error": "replace_body needs the current document first, "
                             "and this one could not be read",
                    "hint": "call read_document — if it fails, say so "
                            "instead of writing a replacement from memory",
                })
                _record_call(traced, call_id, name, args, out, started, 0)
                return out, 0
        # Degenerate-loop guard. A byte-identical call learns nothing new —
        # these tools are deterministic within a turn — yet a small model
        # that gets an error back retries the same call verbatim: a 1.7B
        # looped calculate(len('…')) twelve times at ~15s of inference each
        # and timed out the staging gate (attest 28604). Two identical
        # calls pass (one honest retry); the third answers from here with a
        # redirect instead of dispatching. This caps nothing else — new
        # arguments always run, however many of them an investigation takes.
        if traced is not None:
            sig = json.dumps(args, sort_keys=True, default=str)
            repeats = sum(
                1 for t in traced
                if t.get("tool") == name
                and json.dumps(t.get("args"), sort_keys=True,
                               default=str) == sig
            )
            if repeats >= 2:
                out = json.dumps({
                    "error": f"{name} was already called with exactly these "
                             f"arguments {repeats} times this turn, with "
                             "the same outcome each time",
                    "hint": "the result will not change — use what you "
                            "already have, change the arguments, or answer "
                            "now",
                })
                _record_call(traced, call_id, name, args, out, started, 0)
                return out, 0
        # Anything the tool writes from here is attributable to this call,
        # not merely to the turn. Scoped, so the id comes off again when the
        # call ends — a later write belongs to the turn, not to whichever
        # tool happened to run last.
        # Ambient by default: the context is a contextvar set by whoever is
        # driving, so the executor does not have to carry it. The parameter
        # stays for tests that want to hand in their own — and it must not
        # travel in the payload dict, which some proxy clients serialise to
        # JSON and which a module does not survive.
        scope = (audit or audit_context).tool_call(call_id, name)
        with scope:
            try:
                out, raw_len = await asyncio.wait_for(
                    self._dispatch_inner(
                        client, name, args, studio=studio,
                        nav_routes=nav_routes, pending_nav=pending_nav,
                        budget=budget, name_cache=name_cache,
                        traced=traced, call_id=call_id, started=started,
                        doc=doc, studio_editor=studio_editor, message=message,
                    ),
                    timeout=TOOL_CALL_TIMEOUT_S,
                )
                # Where the turn stands, appended once here rather than at
                # each of the three places a result is capped: every path
                # out of _dispatch_inner funnels through this return, so
                # one line covers them all — including the ones that answer
                # with an error, which are exactly when a model most needs
                # to know how much turn is left.
                return tool_budget.attach_pacing(
                    out, tool_budget.pacing_note(
                        budget, _calls_so_far(traced))), raw_len
            except asyncio.TimeoutError:
                out = json.dumps({
                    "error": (f"{name} timed out after "
                              f"{TOOL_CALL_TIMEOUT_S:.0f}s"),
                    "hint": "narrow the query, or try a different tool",
                })
                _record_call(traced, call_id, name, args, out, started, 0)
                return out, 0

    async def _dispatch_inner(
        self, client, name: str, args: dict, *,
        studio, nav_routes: list, pending_nav: list,
        budget: list[int], name_cache: dict,
        traced: list | None, call_id: str, started: float,
        doc=None, studio_editor: dict | None = None, message: str = "",
    ) -> tuple[str, int]:
        """The dispatch itself, once provenance is in scope."""
        # The story verbs that need the turn's bound DocOps: reads, the
        # listing and creation, and every edit that is saved rather than
        # proposed. None means the call is a card or not a story verb.
        story = await self._answer_story(client, name, args, doc=doc,
                                         studio=studio)
        if story is not None:
            out, counted = story
            # A save receipt is answered locally, like the Studio's: 0.
            raw_len = len(out) if counted else 0
            if counted:
                out, budget[0] = tool_budget.cap_tool_result(
                    out, budget[0], tool_budget.per_result_cap(budget))
            _record_call(traced, call_id, name, args, out, started, raw_len)
            return out, raw_len

        # `at_char` is the model's coordinate; `at_block` is the editor's.
        # Converted here, once, where the stored document is in scope —
        # rather than in the browser, where the buffer may have moved on
        # and the offsets would no longer mean what the model measured.
        #
        # It rides back in the RESULT, never in `args`. The card is matched
        # to its refusal by comparing the args the server saw with the args
        # the card was drawn from; adding a field here would make every
        # positioned widget fail that comparison and lose its refusal.
        at_block = await _resolve_at_block(doc, name, args)

        # Everything that needs the turn's bound Studio, in one place: the
        # Studio verbs themselves, and the proposal that embeds one of its
        # plots in the article. insert_studio_plot is a proposal and would
        # otherwise be answered further down in `_propose`, but it is
        # answered here for the same reason read_document is — the object
        # it needs is bound to the turn, not reachable from execute_tool,
        # whose signature llm_service and several tests already call.
        #
        # The open query's proposal sits here too, decided BEFORE the
        # Studio ops run. The query under the user's cursor is theirs, not
        # the project's: new text for it is a diff the editor shows, never
        # a write, so it needs no bound Studio — only to know which query
        # is open. update_query is turned away from that same query for the
        # same reason, and both decisions read `studio_editor`.
        if (name in studio_tools.STUDIO_ACTIONS
                or name in (studio_tools.PROPOSE_QUERY_TOOL_NAME,
                            "mcp__gmr__insert_studio_plot")):
            out = await self._answer_studio(
                client, name, args, studio=studio,
                studio_editor=studio_editor, at_block=at_block)
            _record_call(traced, call_id, name, args, out, started, 0)
            return out, 0

        if name == navigation.NAVIGATE_TOOL_NAME:
            # Runs in the browser, not here. The result is only the model's
            # receipt; the panel moves because of the `navigate` SSE event,
            # and the closures cannot yield one — so the emit rides along in
            # `pending_nav` and the stream loop sends it. Dropping it is what
            # made the assistant claim to navigate while the page stayed put.
            result, emit = navigation.navigate_result(
                args.get("path", ""), nav_routes,
            )
            if emit:
                pending_nav.append(emit)
            _record_call(traced, call_id, name, args, result, started, 0)
            return result, 0

        files = getattr(budget, "files", None)
        raw = await self._looked_up(client, name, args, files, at_block, message)
        # Keep the id->name mapping fresh from every result, so the status
        # line says "Investigating Siemens Energy AG/ADR" rather than a UUID.
        # Read from the FULL result, before the budget cap truncates it.
        try:
            _capture_names(name_cache, json.loads(raw))
        except (ValueError, TypeError):
            pass
        capped, budget[0] = tool_budget.cap_tool_result(
            raw, budget[0], tool_budget.per_result_cap(budget))
        _record_call(traced, call_id, name, args, capped, started, len(raw))
        if files is not None and calc_tools.SANDBOX_URL and _returns_data(name):
            capped = files.add(raw, capped)
        return capped, len(raw)

    async def _looked_up(self, client: httpx.AsyncClient, name: str, args: dict,
                         files, at_block, message: str = "") -> str:
        """What a tool answered, and never nothing: see EMPTY_RESULT."""
        if name == calc_tools.CALC_TOOL_NAME:
            raw = await calc_tools.run(client, args, files)
        else:
            raw = _with_at_block(await self.execute_tool(client, name, args), at_block)
            if name == harness.RECORD_CLAIMS and '"recorded"' in raw:
                # A green or red verdict is recorded only if its review keeps
                # it (src/ask/review.py), so the answer written next agrees.
                objection = await self._reviewer().objection(message, args.get("claims") or [])
                if objection:
                    raw = json.dumps({"error": f"not recorded: {objection}"})
        return raw if (raw or "").strip() else EMPTY_RESULT

    async def _search_entities(self, client: httpx.AsyncClient, args: dict) -> str:
        """Find entities by name, through the hybrid search store.

        `/search` matches substrings against the stored name, so it only
        finds an entity if you already spell it the way the register does.
        Asked to write about a Bulgarian nuclear plant, a model searched
        "Kozloduy NPP" and got nothing five times over -- the graph holds
        `„АЕЦ Козлодуй“ ЕАД`, in Cyrillic -- and recovered the ids only by
        dropping to raw Cypher. `/search/results`, which the UI has used all
        along, is lexical + vector with RRF fusion and answers that same
        query with the right authority.

        Falls back to `/search` when the hybrid store cannot answer. It is
        the weaker endpoint, but a degraded search beats a dead tool, and
        the store is not up in every environment yet.
        """
        params = {"q": args.get("query", ""), "limit": args.get("limit", 5)}
        try:
            r = await client.get(f"{self._gmr_api_url}/search/results",
                                 params=params)
            r.raise_for_status()
            body = r.json()
            if not isinstance(body, dict):
                # A 200 carrying something other than an object is a broken
                # upstream, not an empty result -- fall back rather than
                # report "nothing found" for a search that never ran.
                raise ValueError("hybrid search returned a non-object body")
            return json.dumps(_group_hybrid_results(body))
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            r = await client.get(f"{self._gmr_api_url}/search", params=params)
            if r.status_code >= 400:
                return json.dumps({"error": f"search is unavailable right now (HTTP {r.status_code}); "
                                            "try again, or say it could not be checked"})
            return r.text

    async def _investigate_from_args(
        self, client: httpx.AsyncClient, args: dict,
    ) -> str:
        """`investigate_entity` with the tool's argument names unpacked.

        The canonical getter composes profile + contracts + graph in one
        response, dispatching by label internally; this only adapts the
        call shape so it can sit in `_COMPOSED_TOOLS` beside the others.
        """
        return await self._investigate(
            client, args.get("entity_id", ""),
            depth=int(args.get("depth", 1) or 1),
            contract_limit=int(args.get("contract_limit", 20) or 20),
        )

    async def execute_tool(
        self, client: httpx.AsyncClient, name: str, args: dict,
    ) -> str:
        """Dispatch a tool call to the GMR API and return its body as text."""
        try:
            # The tools that COMPOSE a response rather than proxy one
            # endpoint, dispatched together so the chain below stays a
            # single shape: call an endpoint, hand back its body.
            composed = _COMPOSED_TOOLS.get(name)
            if composed:
                return await getattr(self, composed)(client, args)
            if name == "mcp__gmr__find_paths":
                r = await client.get(
                    f"{self._gmr_api_url}/graph/paths/find",
                    params={
                        "from": args.get("from_id", ""),
                        "to": args.get("to_id", ""),
                    },
                )
            elif name in _LOCAL_TOOLS or name in doc_tools.FIELD_PROPOSALS:
                # Locally-answered tools, one delegating return: the probe
                # passes through the guarded proxies (its result rides the
                # shared budget cap like any other), and proposals are
                # notifications the frontend applies with user auth.
                return await self._local_tool(client, name, args)
            elif name in legacy_tools.LEGACY_TOOLS:
                r = await legacy_tools.fetch(
                    client, self._gmr_api_url, name, args)
            elif any(t["function"]["name"] == name
                     for t in await self._get_generated_tools(client)):
                # Fetched here, not read from the cache: the engines fetch
                # their tool specs directly, so nothing else fills it and a
                # bare cache read made every generated tool "Unknown".
                return await self._execute_generated(client, name, args)
            else:
                return json.dumps({"error": f"Unknown tool: {name}"})

            return (json.dumps({"error": f"API {r.status_code}"})
                    if r.status_code >= 400 else r.text)
        except (httpx.ConnectError, httpx.TimeoutException, httpx.HTTPError) as exc:
            return json.dumps({"error": str(exc)[:200]})

    async def _local_tool(
        self, client: httpx.AsyncClient, name: str, args: dict,
    ) -> str:
        """Tools answered here rather than by a fontem-api GET."""
        if name == probe_tools.PROBE_TOOL_NAME:
            return await probe_tools.execute(client, self._gmr_api_url, args)
        if name == calc_tools.CALC_TOOL_NAME:
            return calc_tools.execute(args)
        if name == harness.ADD_CHART:
            # An answer's chart: checked against the data like a Studio plot,
            # kept by the answer (src/ask/service.py reads it back).
            return await harness.add_chart(client, self._gmr_api_url, args)
        if name in harness.ASK_TOOLS:
            # An answer's record of its claims or of a data gap: validated
            # and echoed. The ask service reads them back off the turn's tool
            # results (src/ask/service.py); `_looked_up` has a green or red
            # verdict reviewed first.
            return harness.answer(name, args)
        return await self._propose(client, name, args)

    async def _propose(
        self, client: httpx.AsyncClient, name: str, args: dict,
    ) -> str:
        """One proposal, validated to the standard its verb declares."""
        if name == "mcp__gmr__propose_edit":
            # Legacy: replays from stored conversations. Never advertised.
            return json.dumps({"proposed": True, "action": args.get("action")})
        if name in doc_tools.FIELD_PROPOSALS:
            field = doc_tools.FIELD_PROPOSALS[name]
            if not str(args.get(field) or "").strip():
                return json.dumps(
                    {"error": f"{field} is required and was empty"})
            return json.dumps({"proposed": True,
                               "action": PROPOSAL_TOOL_ACTIONS[name]})
        return await self._validate_widget(client, args)

    async def _answer_studio(self, client, name: str, args: dict, *,
                             studio, studio_editor: dict | None,
                             at_block) -> str:
        """One answer for everything that needs the turn's bound Studio.

        Kept out of _dispatch_inner so that function stays a table of
        contents: which surface answers which name. The order here is the
        decision — the open query's proposal and the guard on rewriting it
        come BEFORE the Studio ops, because both are about the query under
        the user's cursor rather than about the project, and neither needs
        a bound Studio to be answered.
        """
        if name == studio_tools.PROPOSE_QUERY_TOOL_NAME:
            out = await self._propose_query(client, args, studio_editor)
        elif _targets_open_query_text(name, args, studio_editor):
            # A write-through to the text under the user's cursor. The
            # editor holds a draft the server has never seen, so a save
            # here would both overwrite it and skip the review the
            # proposal exists for. Name and language changes pass: they
            # do not touch what the user is typing.
            out = json.dumps({
                "error": "this query is open in the user's editor; "
                         "propose the change with "
                         "mcp__gmr__studio_propose_query so the user "
                         "can review it",
            })
        # Server-side, as the asking user. The service checks access on
        # every call, so this cannot reach a project the user could not
        # open themselves.
        elif studio is None:
            out = json.dumps({
                "error": "the Data Studio is not available for this turn",
            })
        elif name == "mcp__gmr__insert_studio_plot":
            out = _with_at_block(
                await self._validate_studio_plot(studio, args), at_block)
        else:
            # The turn's own client and the API it already talks to,
            # handed over so a Studio write can be checked against the
            # same engines the user's Run button uses before it is saved.
            out = await studio.execute(name, args, client=client,
                                       api_url=self._gmr_api_url)
        return out

    async def _propose_query(self, client, args: dict,
                             studio_editor: dict | None) -> str:
        """New text for the open query, checked before it becomes a diff.

        Same standard as add_query: the engine is asked first, and a query
        it rejects is withdrawn with the engine's own words — the user
        must not be the one to discover that the proposed fix does not
        parse. A query that could not be CHECKED is still proposed, with
        the warning attached, for the reason studio_validation gives: an
        outage is not a fault in the query. Nothing here writes; the
        receipt is what the model reads back and the diff is drawn by the
        editor from the status event.
        """
        refusal = _proposal_refusal(args, studio_editor)
        if refusal:
            return json.dumps(refusal)
        query = str(args.get("query") or "")
        lang = _proposal_lang(args, studio_editor)
        receipt = {
            "proposed": True,
            "action": PROPOSAL_TOOL_ACTIONS[studio_tools.PROPOSE_QUERY_TOOL_NAME],
            "project_id": studio_editor["project_id"],
            "query_id": studio_editor["query_id"],
            "lang": lang,
            "columns": [],
            "warnings": [],
        }
        if client is None:
            # Unit tests hand in no engine. The same shape as an engine we
            # could not reach: proposed, and honest about the check.
            receipt["warnings"].append("the query was not checked")
            return json.dumps(receipt)
        verdict = await studio_validation.validate_query(
            client, self._gmr_api_url, lang, query)
        if not verdict.ok:
            return json.dumps({
                "error": "the proposal was withdrawn because the query does "
                         "not work: " + "; ".join(verdict.errors),
                "hint": "fix the query and propose it again",
            })
        receipt["columns"] = list(verdict.columns)
        receipt["warnings"] = list(verdict.warnings)
        return json.dumps(receipt)

    async def _answer_story(self, client, name: str, args: dict, *, doc,
                            studio) -> tuple[str, bool] | None:
        """A story verb answered against the turn's DocOps, or None.

        Returns (result, whether it counts against the turn's tool budget).
        Reads do -- a story is the largest thing a tool returns -- and a save
        receipt does not. None leaves the call to the card path below: an
        edit to the story the user is reviewing in their editor.
        """
        if name in _STORY_READS:
            return await _read_story(doc, name, args), True
        saved = (name in STORY_WRITE_TOOLS and doc is not None
                 and not doc.proposes(args.get("story_id")))
        if name == "mcp__gmr__find_in_document" or (
                name == "mcp__gmr__replace_part" and not saved):
            # Both need the STORED document; replace_part here is the card,
            # computed server-side so what the user sees is what was checked.
            return await _answer_doc_edit(doc, name, args), True
        if saved:
            # Saved, not proposed: any story but the one the user is
            # reviewing edits to in their editor. See DocOps.proposes.
            return await self._write_story(client, name, args, doc=doc,
                                           studio=studio), False
        return None

    async def _write_story(self, client, name: str, args: dict, *, doc,
                           studio) -> str:
        """One edit, saved to the story's draft as the asking user.

        Each verb validates to the same standard as its card: what would
        not render is refused before anything is written. The result is the
        save's receipt, with the charts and placeholders now in the story,
        so the model can check its work without another read.
        """
        story = args.get("story_id")
        if name in doc_tools.FIELD_PROPOSALS:
            return await _write_field(doc, name, args)
        if name == "mcp__gmr__replace_part":
            try:
                start, end = int(args.get("start")), int(args.get("end"))
            except (TypeError, ValueError):
                return json.dumps({"error": "start and end must be integers, as "
                                            "returned by find_in_document"})
            new_text = str(args.get("new_text") or "")
            return await doc.write(story, lambda current: _spliced(
                current, start, end, new_text), retry=False)
        node = await self._chart_node(client, name, args, studio)
        if "error" in node:
            return json.dumps(node)
        placed: dict = {}

        def insert(current):
            revised, placed["placed"] = doc_edit.insert_block(
                current, node, after_text=args.get("after_text"),
                at_char=args.get("at_char"))
            return revised
        out = json.loads(await doc.write(story, insert))
        if out.get("saved"):
            out.update(placed)
            out["inserted"] = doc_edit.label_for(node)
        return json.dumps(out)

    async def _chart_node(self, client, name: str, args: dict, studio) -> dict:
        """The widget an insert verb would add, validated, or {"error": ...}."""
        if name == "mcp__gmr__insert_studio_plot":
            checked = json.loads(await self._validate_studio_plot(studio, args))
            if checked.get("error"):
                return checked
            return {"type": "widget", "attrs": {
                "widget_type": "pipeline", "schema_version": 1,
                # The plot's own name: what its marker says, and what a
                # placeholder written before it was inserted is matched by.
                "title": checked["plot_name"],
                "data_params": checked["data_params"],
                "ui_params": checked["ui_params"]}}
        checked = json.loads(await self._validate_widget(client, args))
        if checked.get("error"):
            return checked
        attrs = {"widget_type": args["widget_type"], "schema_version": 1,
                 "entityId": str(args["entityId"]).strip()}
        if args.get("depth"):
            attrs["depth"] = int(args["depth"])
        return {"type": "widget", "attrs": attrs}

    async def _validate_studio_plot(self, studio, args: dict) -> str:
        """Resolve the plot before it becomes a card.

        Same standard as _validate_widget below: the Apply button is not
        where a user should discover that a plot id was invented or that
        the chart was never configured. The recipe rides back in the tool
        result so the card carries what the editor needs — the frontend
        does not have to fetch the plot a second time to apply it, and
        what the user sees proposed is what was validated.
        """
        if studio is None:
            return json.dumps({
                "error": "the Data Studio is not available on this turn"})
        project_id = str(args.get("project_id") or "").strip()
        plot_id = str(args.get("plot_id") or "").strip()
        if not project_id or not plot_id:
            return json.dumps({
                "error": "project_id and plot_id are both required",
                "hint": "get them from studio_get_project",
            })
        try:
            recipe = await studio.plot_recipe(project_id, plot_id)
        except Exception as exc:  # pylint: disable=broad-except
            # A missing project raises out of the service; to the model
            # that is the same answer as a missing plot, and it must not
            # look like a platform fault.
            return json.dumps({
                "error": f"cannot read plot {plot_id!r}: {exc}"[:200],
                "hint": "list your projects with studio_list_projects",
            })
        if recipe.get("error"):
            return json.dumps(recipe)
        return json.dumps({
            "proposed": True,
            "action": PROPOSAL_TOOL_ACTIONS["mcp__gmr__insert_studio_plot"],
            "plot_name": recipe["name"],
            "data_params": recipe["data_params"],
            "ui_params": recipe["ui_params"],
            # How to refer to this chart in prose, NOW, without waiting for
            # the user to accept the card. A model placing several charts
            # in one turn cannot quote a number for them -- they are not in
            # the saved document yet, so read_document cannot count them --
            # and one that wrote the body first ended up describing a chart
            # it never managed to insert. The label resolves on its own,
            # so this marker works before and after the card is accepted.
            "marker": f"[[chart: {recipe['name']}]]",
        })

    async def _validate_widget(
        self, client: httpx.AsyncClient, args: dict,
    ) -> str:
        """Refuse a widget that would not render, before it becomes a card.

        The user's Apply button must never be the discovery mechanism for a
        typo'd widget type or an entity id the model invented. The entity
        check goes through `_resolve_profile`, which knows the skeleton-200
        trap: a name proves existence, a 200 alone proves nothing.
        """
        widget_type = str(args.get("widget_type") or "")
        if widget_type not in WIDGET_TYPES:
            return json.dumps({
                "error": f"unknown widget_type {widget_type!r}",
                "hint": f"one of: {', '.join(WIDGET_TYPES)}",
            })
        entity_id = str(args.get("entityId") or "").strip()
        if not entity_id:
            return json.dumps({"error": "entityId is required"})
        label, profile = await self._resolve_profile(client, entity_id)
        if not label:
            return json.dumps({
                "error": f"no entity with id {entity_id!r}",
                "hint": "resolve the id with search_entities first",
            })
        depth = args.get("depth")
        if depth is not None and not 1 <= int(depth) <= 3:
            return json.dumps({"error": "depth must be between 1 and 3"})
        return json.dumps({
            "proposed": True,
            "action": PROPOSAL_TOOL_ACTIONS["mcp__gmr__insert_widget"],
            # The resolved name rides back so the model can narrate the
            # card ("added a graph view of Siemens AG") without a second
            # lookup. Read through `entity_name`, not `profile["name"]`:
            # fontem-api calls it `company_name` / `authority_name`, so
            # the raw get always returned null and every widget the model
            # proposed was narrated as nameless.
            "entity_name": entity_name(profile) or None,
        })

    #: The labels an id may resolve to, and the endpoint that serves each.
    #: Order is dispatch order — companies are the common case.
    _PROFILE_ENDPOINTS = (("Company", "companies"), ("Authority", "authorities"))

    async def _resolve_profile(
        self, client: httpx.AsyncClient, entity_id: str,
    ) -> tuple[str, dict]:
        """Find which label an id belongs to. ("", {}) when it belongs to none.

        Dispatch is on the NAME, not on the status code.

        A 200 is not proof the entity exists. fontem-api answers
        /companies/<anything> AND /authorities/<anything> with a skeleton —
        the id echoed back and every other field null — so an id that was
        never in the graph comes back looking like a real, empty company.

        Left unchecked the assistant then reports "X is a Company (unknown
        country) with no EU procurement contracts in the graph" about
        something that does not exist. That is worse than an error: it is a
        confident negative finding, indistinguishable from a real one,
        manufactured by us and handed to the model as fact. On a platform
        whose whole claim is that figures trace back to a source, it is the
        worst failure available.

        The skeleton is also why a `404 -> try Authority` fallthrough cannot
        work: /companies never 404s, so the Authority leg was unreachable
        and EVERY authority was diagnosed as a nonexistent company. Metro
        Mondego — 1 contract, €986,546 — came back as "no known entity".

        So each endpoint is tried in turn and the first that yields a name
        wins: a real entity always has one, and nothing else in the
        skeleton distinguishes it.
        """
        for label, path in self._PROFILE_ENDPOINTS:
            resp = await client.get(f"{self._gmr_api_url}/{path}/{entity_id}")
            if resp.status_code >= 400:
                continue
            try:
                body = resp.json()
            except (ValueError, TypeError):
                continue
            if isinstance(body, dict) and entity_name(body):
                return label, body
        return "", {}

    async def _investigate(
        self,
        client: httpx.AsyncClient,
        entity_id: str,
        *,
        depth: int = 1,
        contract_limit: int = 20,
    ) -> str:
        """Resolve an entity by id (across labels), pull profile + contracts +
        graph neighbourhood, return one composite JSON payload.

        Dispatch order: try Company, then Authority. The chosen label is
        included in the response so the model knows what it's looking at.
        """
        depth = max(1, min(depth, 3))
        label, props = await self._resolve_profile(client, entity_id)

        if not label:
            return json.dumps({
                "error": f"entity {entity_id} not found",
                "detail": (
                    "The id did not match any entity. Do not report this as "
                    "an entity with no contracts — it is not an entity. Use "
                    "an id returned by search_entities."
                ),
                "tried_labels": ["Company", "Authority"],
            })

        # Contracts — endpoint is per-label.
        contracts_url = (
            f"{self._gmr_api_url}/companies/{entity_id}/contracts"
            if label == "Company"
            else f"{self._gmr_api_url}/authorities/{entity_id}/contracts"
        )
        contracts_resp = await client.get(
            contracts_url, params={"limit": contract_limit},
        )
        try:
            contracts = (
                contracts_resp.json()
                if contracts_resp.status_code < 400 else []
            )
        except (ValueError, TypeError):
            contracts = []
        if isinstance(contracts, dict) and "contracts" in contracts:
            contracts = contracts["contracts"]
        contracts_shown = len(contracts) if isinstance(contracts, list) else 0
        # The graph's OWN total, not the size of the page we just fetched.
        #
        # This used to be len(contracts), which is capped by contract_limit —
        # so the assistant told a user "Siemens AG … with 5 EU procurement
        # contract(s) in the graph" when the graph said 8, and understated
        # every entity with more contracts than the limit. The true figure
        # was already sitting in props["contract_count"], unread. On a
        # platform whose claim is that figures trace to a source, a
        # confidently wrong figure is the worst defect available.
        total = props.get("contract_count") if isinstance(props, dict) else None
        contract_count = total if isinstance(total, int) else contracts_shown

        # Graph neighbourhood (depth 1 unless caller bumped).
        graph_resp = await client.get(
            f"{self._gmr_api_url}/graph/{entity_id}",
            params={"depth": depth},
        )
        try:
            graph = (
                graph_resp.json()
                if graph_resp.status_code < 400 else {}
            )
        except (ValueError, TypeError):
            graph = {}

        # Order is what survives the per-result cap: dispatch keeps the
        # head of a result and drops the rest (8,000 characters on a small
        # model, see tool_budget.per_result_cap), and a real company
        # (Sanofi CZ, staging, 2026-10-11) came to 9,275 before any Wikidata.
        # So the short, high-value parts lead and the bulky ones follow.
        #
        # The counts belong to the head too. They sat after the contracts
        # list, and once the Wikidata block joined the head a well-linked
        # company (Siemens AG, testing, 2026-10-23) ran past the cap with
        # its count cut off — the scripted agent of ASSIST-23 found no count
        # in a result that had one.
        result = {
            "label": label,
            "entity_id": entity_id,
            "summary": _build_summary(label, props, contract_count),
            # Both numbers, because they differ and the difference matters:
            # the model must not describe a page as the whole set.
            "contract_count": contract_count,
            "contracts_shown": contracts_shown,
        }
        wikidata = await self._wikidata(client, props)
        if wikidata:
            result["wikidata"] = wikidata
        result |= {
            "props": slim_props(props),
            "contracts": ([slim_contract(c) for c in contracts]
                          if isinstance(contracts, list) else contracts),
            "graph": slim_graph(graph),
        }
        return json.dumps(result)

    async def _wikidata(self, client: httpx.AsyncClient, props) -> dict | None:
        """What Wikidata says about the entity, when the consolidator has
        linked it to an item (``wikidata_qid`` on the profile).

        Best effort: a mirror outage costs the block, never the
        investigation.
        """
        qid = props.get("wikidata_qid") if isinstance(props, dict) else None
        if not qid:
            return None
        try:
            resp = await client.get(f"{self._gmr_api_url}/wikidata/{qid}")
            if resp.status_code >= 400:
                return None
            item = resp.json()
        except (httpx.HTTPError, ValueError):
            return None
        return compact_wikidata(item) if isinstance(item, dict) else None


def from_env() -> "ToolRuntime":
    """Build a runtime from the standard env vars."""
    return ToolRuntime(
        gmr_api_url=os.environ.get("GMR_API_INTERNAL", _DEFAULT_GMR_API),
    )


#: Tools answered by composing several calls, rather than by proxying one
#: endpoint. Keyed here so `execute_tool`'s chain has one shape and one
#: return for all of them.
#: Tools answered here rather than by a fontem-api GET (see `_local_tool`),
#: besides the field proposals, which doc_tools names.
_LOCAL_TOOLS = frozenset({
    probe_tools.PROBE_TOOL_NAME, calc_tools.CALC_TOOL_NAME,
    "mcp__gmr__propose_edit", "mcp__gmr__insert_widget",
}) | harness.ASK_TOOLS


def _returns_data(name: str) -> bool:
    """Whether a tool's result is something to compute with, as opposed to a
    calculation, an edit or an answer's own record."""
    return name.startswith("mcp__gmr__") and (
        name == probe_tools.PROBE_TOOL_NAME or name not in _LOCAL_TOOLS)


_COMPOSED_TOOLS = {
    "mcp__gmr__search_entities": "_search_entities",
    "mcp__gmr__investigate_entity": "_investigate_from_args",
}
