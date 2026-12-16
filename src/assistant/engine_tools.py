"""The per-turn tool surface, defined once for every executor.

Three engines now build a turn: the native loop, LangGraph, and PydanticAI.
Which tools the model is offered -- and in what order -- is a product
decision, not an implementation detail of whichever harness is driving:

  * ``navigate`` leads the array when the client sent a site map. With it
    appended last the 4B stopped calling it at all -- no error, just
    silence. Position is behaviour here, not style.
  * ``propose_edit`` is present only when the caller has an editing surface.
    Deriving that from the article's TEXT instead of the client's own state
    withdrew the tool at exactly the moment a user asked for their first
    paragraph, and cost a day to find.
  * The generated tools follow, core first.

If two engines disagree about any of that, running the same battery against
both measures the tool list rather than the loop, which is the only reason
to have more than one.
"""
from __future__ import annotations

from src.assistant import (
    calc_tools, generated_tools, local_models, mock_llm, navigation, schema_context,
    studio_tools,
)
from src.ask import harness
from src.ask.routing import Route


def _builtin_tools() -> list[dict]:
    """Imported lazily: tool_runtime imports this module's siblings, and a
    module-level import here would close the cycle."""
    # pylint: disable=import-outside-toplevel,cyclic-import
    from src.assistant.tool_runtime import _TOOLS
    return list(_TOOLS)


#: Built-in tools the model is offered. `find_paths` is deliberately absent:
#: it is the least-used tool, it needs two resolved entity ids before it can
#: be called at all, and on a 4B it was being chosen over search_entities for
#: questions search answers — a wrong turn the model cannot recover from
#: because the tool then errors on ids it never had. It stays implemented for
#: saved conversations; it is simply not advertised.
OFFERED_BUILTINS = (
    "mcp__gmr__search_entities",
    "mcp__gmr__investigate_entity",
    # The document surface. read_document sees the report; the four
    # proposal verbs each carry required params only. propose_edit — one
    # required field and six optional flags whose validity depended on it —
    # joins find_paths: implemented for stored conversations, no longer
    # advertised. In the sessions that motivated the split it was never
    # called once.
    "mcp__gmr__read_document",
    # Any story the user can open, by id -- not only the one on screen.
    "mcp__gmr__list_stories",
    "mcp__gmr__create_story",
    "mcp__gmr__set_title",
    "mcp__gmr__set_abstract",
    "mcp__gmr__replace_body",
    # Character-addressed editing. replace_body costs the whole article to
    # change a sentence, which on a long data story is most of a turn's
    # output budget spent restating text nobody asked to change. find
    # locates, replace_part changes; both address body_text from
    # read_document. See doc_edit.py for the coordinate space.
    "mcp__gmr__find_in_document",
    "mcp__gmr__replace_part",
    "mcp__gmr__insert_widget",
    # The bridge between the two halves of the product: a chart built in
    # Studio, embedded in the article being written. Without it the model
    # could build a plot and then had nowhere to put it — in the session
    # that motivated this it built the chart, could not embed it, and
    # described it in prose instead.
    "mcp__gmr__insert_studio_plot",
    # The guarded probe: read-only, capped, same proxies as the Run button.
    # For one-off counts and keys checks; the prompt sends anything worth
    # keeping to a Studio project instead.
    "mcp__gmr__query_graph",
    # Arithmetic with a witness: a number computed here is a tool result
    # the grounding check can see the provenance of; the same number
    # computed in the model's head reads as invented.
    "mcp__gmr__calculate",
)

#: Generated tools (from fontem-api's annotated endpoints) the model is
#: offered. Deliberately one.
#:
#: The generated set had grown to eleven narrow endpoints — contract_sectors,
#: dataset_year_coverage, company_cohesion_grants and so on — that between
#: them still could not answer "which contracts involve Israeli companies",
#: while crowding the array a small model has to choose from. A wide surface
#: of near-misses is worse than a narrow one: it costs tokens on every turn
#: and it gives a 4B more ways to pick wrong.
#:
#: `get_doc` earns its place because the documentation index rides in the
#: prefill, so the model already knows what exists and needs only a way to
#: read it. `get_schema` earns its place the hard way: without it the model
#: guessed the graph's edge direction and got zero rows where the data
#: lives. Models whose context clears the schema_context threshold carry
#: the same payload in prefill and rarely need the tool; everyone else
#: pays a turn for it instead of prefix.
OFFERED_GENERATED = ("get_doc", "get_schema")


#: What a signed-out visitor may use: open a page, and read the data, the same
#: read-only tools a visitor's search-bar answer already has (harness.DATA_TOOLS)
#: plus the documentation and the schema. Since 2026-11-18; navigate alone before.
#: Nothing here writes, and it is an allowlist: a tool added later stays withheld
#: until someone decides otherwise. What it costs is bounded by the visitors'
#: daily cap (src/assistant/spending.py) and a short step budget (service.py).
ANONYMOUS_TOOLS = frozenset({navigation.NAVIGATE_TOOL_NAME, *harness.DATA_TOOLS,
                             *OFFERED_GENERATED})


#: What a small-context model is offered. The full surface is 16+ tools on
#: a plain page and the repo has already measured what that does: "sixteen
#: broke the 4B outright — it stopped finishing turns", and the staging
#: gate caught the 1.7B failing to select `navigate` the first time the
#: widened surface shipped. Small models get the verbs a task needs — the
#: discovery chain, the document loop, the calculator, and the Studio loop
#: from create to RUN — not the full instrument panel. The boundary reuses
#: the schema tier: a model too small to carry the schema in prefill is too
#: small to choose among twenty tools.
COMPACT_BUILTINS = (
    "mcp__gmr__search_entities",
    "mcp__gmr__investigate_entity",
    "mcp__gmr__read_document",
    "mcp__gmr__set_title",
    "mcp__gmr__replace_body",
    # find_in_document/replace_part are deliberately NOT here. A small
    # model would benefit from not restating the article, but tool COUNT
    # is the binding constraint at this tier — sixteen broke a 4B, and
    # test_compact_surface caps the width at the twelve that worked.
    # Focused editing is a full-surface feature.
    "mcp__gmr__calculate",
)

COMPACT_STUDIO = (
    "mcp__gmr__studio_list_projects",
    "mcp__gmr__studio_get_project",
    "mcp__gmr__studio_create_project",
    "mcp__gmr__studio_add_query",
    "mcp__gmr__studio_run_query",
    "mcp__gmr__studio_add_plot",
)


def offers_tools(payload: dict) -> bool:
    """Whether this call is an agent turn or a plain completion.

    A caller that only wants text back -- the rolling conversation summary --
    says ``"tools": False``. Withdrawing the editor is not the same thing:
    with ``has_editor`` false the search, investigate, calculate and Studio
    tools are all still offered, and a small model asked to summarise a
    transcript full of tool calls makes more of them. On testing the 1.7B
    did exactly that, looped, and held the user's question for 180s behind
    a "summary" that was a raw calculate call (2026-10-11, ASSIST-22).
    """
    return payload.get("tools") is not False


async def tool_specs_for(client, gmr_api_url: str, payload: dict) -> list[dict]:
    """The tool schemas one engine call offers the model.

    None for a plain completion (see `offers_tools`), and then the API's
    spec is not fetched either; otherwise the turn's surface, with the tools
    generated from that spec. Both executors build their surface here, so
    neither can forget the rule.
    """
    if not offers_tools(payload):
        return []
    anonymous = bool(payload.get("anonymous"))
    gen_tools = await generated_tools.fetch_tools(client, gmr_api_url)
    if payload.get("ask_mode"):
        return ask_tool_specs(gen_tools, payload["ask_mode"],
                              revising=bool(payload.get("ask_revising")))
    return turn_tool_specs(
        gen_tools, bool(payload.get("has_editor")),
        (payload.get("nav") or {}).get("routes") or [],
        anonymous=anonymous, compact=compact_for(payload),
        studio_editor=bool(studio_editor_for(payload, anonymous=anonymous)))


def ask_tool_specs(gen_tools: list[dict], route: str, *, revising: bool = False) -> list[dict]:
    """The tools an answer is offered (src/ask/harness.py), signed in or not.

    The read-only data tools, the ask tools for its route (its chart tool
    among them) and fontem-api's own docs and schema. Never the Studio: an
    answer keeps its charts itself. Never the document tools: no article is
    open. Nor navigate: moving the page would take the reader away from the
    answer they are waiting for.
    """
    builtins = [t for t in _builtin_tools()
                if t["function"]["name"] in harness.DATA_TOOLS]
    specs = builtins + list(harness.tools_for(Route(route), revising=revising))
    docs = [t for t in gen_tools
            if t["function"]["name"] in harness.GENERATED_TOOLS]
    return specs + docs


def allowed_tools_for(payload: dict) -> frozenset | None:
    """The dispatch-time allowlist for a turn, None for no restriction.

    The second gate behind the offered surface, for the callers that have
    no account: a visitor's chat may read the data and open pages, a signed-out
    search-bar answer may read the data and record what it found. Both engines ask this one
    question when they build the turn's tool context.
    """
    if payload.get("ask_mode"):
        # An answer, whoever asked: exactly the surface it was offered.
        return harness.ALLOWED
    if not payload.get("anonymous"):
        return None
    return ANONYMOUS_TOOLS


def compact_for(payload: dict) -> bool:
    """Whether this turn's model gets the compact surface.

    A BYOK credential means a hosted frontier model — full surface. For
    platform models the boundary is the schema tier: too small for the
    schema in prefill means too small to choose among twenty tools.

    The scripted e2e model gets the full surface where it exists: it stands
    in for the frontier models, and `resolve` falling back to the smallest
    local model silently trimmed query_graph out of the marathon scenario —
    the ASSIST-27 gate then failed on a five-call chain.
    """
    if payload.get("credential"):
        return False
    wanted = (payload.get("local_model_id") or "").strip().lower()
    if wanted == mock_llm.MOCK_MODEL_ID and mock_llm.enabled():
        return False
    model = local_models.resolve(payload.get("local_model_id"))
    return model.context_tokens < schema_context.SCHEMA_MIN_CONTEXT_TOKENS


def studio_editor_for(payload: dict, *, anonymous: bool) -> dict | None:
    """The open Studio query the service bound to this turn, or None.

    Always None for a signed-out visitor: the service never binds one for
    them, and an engine must not offer a proposal into an editor nobody
    is signed in to review it under. Both engines ask this one question.
    """
    return None if anonymous else payload.get("studio_editor")


# Each argument is one gate on the surface, and every engine names each
# one at its call site. Bundling them would hide which gates a caller
# passes -- the same way `doc` was once dropped by an engine unnoticed.
# pylint: disable-next=too-many-arguments
def turn_tool_specs(gen_tools: list[dict], has_editor: bool,
                    nav_routes: list, *, anonymous: bool = False,
                    compact: bool = False,
                    studio_editor: bool = False) -> list[dict]:
    """Tool schemas for one turn, in the order the model should see them.

    The Studio tools are unconditional. They run server-side against the
    asking user's own account, so there is nothing to be "open" — and
    requiring an open project was backwards: the agent has a tool to create
    one, and gating on the UI meant it could not use it until the user had
    already done the thing they were asking for.

    The document tools stay gated on the editor, because they genuinely
    need a surface to read from and propose into. That is the difference:
    approval and application are UI concerns, reading and writing the
    user's own projects are not.

    `anonymous` collapses all of that to ANONYMOUS_TOOLS, the read-only ones.
    It is an allowlist rather than a set of subtractions on purpose: a tool
    added later is withheld from signed-out callers until someone decides
    otherwise, which is the direction an unauthenticated surface should fail
    in.

    `studio_editor` is the Studio's own has_editor: the user has a query
    open, so there is a surface to propose new text into. Gated like the
    document tools and for the same reason — a proposal with nowhere to
    land is a tool call that can only fail. Offered at both tiers: it is
    the ONLY way to change the open query, and a small model without it
    would reach for update_query and be refused.
    """
    if anonymous:
        specs = [t for t in _builtin_tools()
                 if t["function"]["name"] in ANONYMOUS_TOOLS]
    else:
        offered = COMPACT_BUILTINS if compact else OFFERED_BUILTINS
        builtins = [t for t in _builtin_tools()
                    if t["function"]["name"] in offered]
        specs = list(navigation.scope_tools(builtins, has_editor=has_editor,
                                            compact=compact))
        studio = [t for t in studio_tools.STUDIO_TOOLS
                  if not compact
                  or t["function"]["name"] in COMPACT_STUDIO]
        specs = specs + studio
        if studio_editor:
            specs.append(studio_tools.PROPOSE_QUERY_TOOL)
    # No site map, no navigate: it cannot succeed without routes to validate
    # against, and a tool that cannot succeed is only something to fail at.
    if nav_routes:
        specs = [navigation.navigate_tool_schema()] + specs
    if not compact and calc_tools.SANDBOX_URL:
        specs = [calc_tools.python_tool() if t["function"]["name"] == calc_tools.CALC_TOOL_NAME
                 else t for t in specs]
    docs = [t for t in gen_tools
            if t["function"]["name"] in OFFERED_GENERATED]
    return specs + docs
