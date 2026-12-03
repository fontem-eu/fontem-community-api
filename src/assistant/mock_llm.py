"""A model that does exactly what the test told it to.

The assistant e2e tests were asserting a 1.7B's judgement. ASSIST-23 asks
for a grounded contract count, which needs `search_entities` then
`investigate_entity` with the id the first one returned; the 1.7B skips the
search and invents an id perhaps half the time, so the test measured the
model rather than the platform. Worse, non-prod serves only the 1.7B while
production defaults to the 4B, so the gate was never measuring what ships
either way.

This is an OpenAI-compatible chat-completions endpoint that plays a scripted
part. Everything else in the turn is real: the same PydanticAI agent, the
same tool schemas, the same ToolRuntime dispatch against the same fontem-api,
the same SSE contract. Only the token generation is replaced — so a test can
assert the exact sequence of tool calls, and a failure means a tool broke
rather than that a small model had an off day.

It is *not* a recording. Each step reads the tool results already in the
conversation and derives the next call from them: the id handed to
`investigate_entity` is the one `search_entities` actually returned. A test
built on it therefore still fails when a tool starts answering differently,
which is the entire point of running it against a deployed environment.

Off unless ``ASSIST_MOCK_MODEL`` is set. The router 404s when disabled and
the model id is not selectable, so the code shipping in the production image
cannot be reached there — asserted by a test, because "it is behind a flag"
is a claim about configuration and configuration drifts.
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from typing import Any

from src.assistant.turn_steps import CALCULATOR_ONLY, HAND_OVER, NO_MORE_TOOLS

#: Reserved id. Deliberately not in ``LOCAL_MODELS`` — it must never appear
#: in the picker, and a user who somehow stored it in a live environment
#: gets the default back rather than a scripted answer.
MOCK_MODEL_ID = "mock-e2e"

#: What a test puts in its prompt to choose a script. Explicit rather than
#: inferred from the wording: a scenario that triggers on a phrase would
#: fire on a real question that happens to contain it.
SCENARIO_MARKER = "E2E-SCENARIO:"


def enabled() -> bool:
    """Whether the mock model exists in this environment at all."""
    return os.environ.get("ASSIST_MOCK_MODEL", "").strip().lower() in (
        "1", "true", "yes", "on",
    )


# ── reading the conversation ───────────────────────────────────


#: What marks the message that pydantic-ai sends a reply back with. It is not the
#: user speaking, so the script carries on. `<retry_feedback>` until 2.68,
#: `<pyai:retry_feedback>` since 2.69 (which also sends it as a plain user
#: message); both end the same way.
_SENT_BACK_MARK = "retry_feedback>"

#: What the server itself adds as the last user message of a request
#: (pydantic_ai_client._stage_notices): the stage's directive, once. It is not
#: the user speaking either, and a model reads past it to the question; the
#: script must too. Without this, the hand-over notice (#397) that follows a
#: proposed card or page left every script with "no scenario requested" one
#: step before its answer (ASSIST-21 in promote 29762, 2026-11-20).
_SERVER_NOTICES = (HAND_OVER, NO_MORE_TOOLS, CALCULATOR_ONLY)
_CLOSING_NOTICE_START = "You have finished looking:"  # ask.harness.closing_directive


def _is_server_notice(text: str) -> bool:
    text = text.strip()
    return text in _SERVER_NOTICES or text.startswith(_CLOSING_NOTICE_START)


def _last_user_text(messages: list[dict]) -> str:
    for msg in reversed(messages):
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, list):  # content parts
            text = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
        else:
            text = str(content or "")
        if _SENT_BACK_MARK not in text and not _is_server_notice(text):
            return text
    return ""


def scenario_tail(messages: list[dict]) -> str:
    """Everything after the last scenario marker, '' when there is none."""
    text = _last_user_text(messages)
    if SCENARIO_MARKER not in text:
        return ""
    # The last marker: a revision's message repeats the question (with its
    # marker) before the feedback, and the feedback names the script.
    return text.rsplit(SCENARIO_MARKER, 1)[1].strip()


def scenario_of(messages: list[dict]) -> str:
    """Which script this turn is running, '' when none was asked for."""
    tail = scenario_tail(messages)
    # The name is the first token; the rest of the prompt is prose for the
    # transcript's benefit.
    return tail.split()[0].strip(".,;:").lower() if tail else ""


def _tool_results(messages: list[dict]) -> list[tuple[str, str]]:
    """(tool name, raw result) for every tool message, oldest first.

    OpenAI-style histories put the name on the tool message; PydanticAI
    sends it, but the assistant message's tool_calls are the authority when
    it does not, so both are consulted.
    """
    names: dict[str, str] = {}
    for msg in messages:
        for call in msg.get("tool_calls") or []:
            fn = (call.get("function") or {})
            if call.get("id"):
                names[call["id"]] = fn.get("name", "")
    out: list[tuple[str, str]] = []
    for msg in messages:
        if msg.get("role") != "tool":
            continue
        name = msg.get("name") or names.get(msg.get("tool_call_id", ""), "")
        out.append((name, str(msg.get("content") or "")))
    return out


#: Where search_entities puts its hits, most useful first. It does not
#: return one list — it returns one per entity type:
#:   {"query": …, "companies": [...], "authorities": [...],
#:    "persons": [...], "lobbyists": [...]}
#: Learned by running the tool against testing, after a first version
#: guessed "results"/"entities" and the e2e failed with the real payload
#: attached. Which is what the e2e is for.
_HIT_LISTS = ("companies", "authorities", "persons", "lobbyists",
              "results", "entities", "matches", "items")

#: Whatever the id is called in a hit, in order of specificity.
_ID_KEYS = ("gmr_id", "entity_id", "authority_id", "id")


def _first_entity_id(raw: str) -> str:
    """Pull an id out of whatever search_entities answered.

    Tolerant on shape and strict on outcome: an empty string here becomes a
    visible MOCK-FAIL in the answer rather than a fabricated id — which is
    the behaviour this whole battery exists to catch a model doing.
    """
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return ""
    for hit in _candidate_hits(data):
        for key in _ID_KEYS:
            value = hit.get(key)
            if isinstance(value, str) and value:
                return value
    return ""


def _candidate_hits(data) -> list[dict]:
    """Every result object in the payload, best list first."""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if not isinstance(data, dict):
        return []
    hits: list[dict] = []
    for key in _HIT_LISTS:
        value = data.get(key)
        if isinstance(value, list):
            hits += [x for x in value if isinstance(x, dict)]
    if hits:
        return hits
    # Nothing recognised: take any list of objects rather than fail on a
    # key we have not seen before. The id lookup below still decides.
    for value in data.values():
        if isinstance(value, list):
            hits += [x for x in value if isinstance(x, dict)]
    return hits


def _contract_count(raw: str) -> str:
    """The count investigate_entity reported, as a string, or ''.

    The tool's own top-level ``contract_count`` first — it is always there
    and always an int (the profile's total when the profile has one, the
    contracts listed otherwise). Only then the profile's properties. Reading
    the profile alone failed the e2e (ASSIST-23, 2026-10-23) the day the
    first "Siemens AG" hit became a record whose profile carries no count:
    the tool had answered, and the script said it had not.
    """
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        # A result cut at the per-result cap is no longer JSON, but its
        # head — where the count is — arrived intact.
        found = re.search(r'"contract_count":\s*(\d+)', raw or "")
        return found.group(1) if found else ""
    if not isinstance(data, dict):
        return ""
    places = [data]
    if isinstance(data.get("props"), dict):
        places.append(data["props"])
    for place in places:
        for key in ("contract_count", "contracts", "total_contracts"):
            value = place.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return str(value)
    return ""


# ── the scripts ────────────────────────────────────────────────


#: A route that exists in fontem-web's manifest. Pinned here so the script
#: cannot ask for somewhere the app cannot go.
NAVIGATE_TARGET = "/about"

#: What the toolchain script looks for. Named once so the script and its
#: tests cannot disagree about the spelling of a tool.
SEARCH = "mcp__gmr__search_entities"
INVESTIGATE = "mcp__gmr__investigate_entity"


def _toolchain_step(messages: list[dict]) -> dict:
    """Search → investigate → read a doc → navigate → answer.

    Each step is chosen by what has already come back, not by a counter, so
    the script cannot drift out of step with the conversation when a tool
    fails and the agent retries.
    """
    results = _tool_results(messages)
    done = [name for name, _ in results]
    if SEARCH not in done:
        return {"tool": SEARCH, "args": {"query": "Siemens AG", "limit": 5}}
    return _toolchain_after_search(results, done)


def _toolchain_after_search(results: list[tuple[str, str]],
                            done: list[str]) -> dict:
    """The rest of the chain, once a search has answered."""
    search_raw = next(raw for name, raw in results if name == SEARCH)
    entity_id = _first_entity_id(search_raw)
    if not entity_id:
        # Say so instead of inventing one. A test reading this text fails
        # with the reason attached — the opposite of what a small model does
        # when it cannot find an id.
        return {"text": "MOCK-FAIL: search_entities returned no usable id. "
                        f"raw={search_raw[:200]}"}

    if INVESTIGATE not in done:
        return {"tool": INVESTIGATE,
                "args": {"entity_id": entity_id, "contract_limit": 5}}

    investigate_raw = next(raw for name, raw in results if name == INVESTIGATE)
    count = _contract_count(investigate_raw)
    if not count:
        return {"text": "MOCK-FAIL: investigate_entity reported no contract "
                        f"count. raw={investigate_raw[:200]}"}

    if "get_doc" not in done:
        return {"tool": "get_doc", "args": {"article_id": "methodology"}}
    if "navigate" not in done:
        # `/about` because it exists. The first version used `/companies`,
        # which is not a route in the manifest — so navigation was correctly
        # refused, no consent prompt was drawn, and the e2e failed on the
        # platform doing the right thing. The server validates the path
        # against the routes the CLIENT sent, which is exactly the check
        # that caught this.
        return {"tool": "navigate",
                "args": {"path": NAVIGATE_TARGET,
                         "reason": "showing where these figures come from"}}
    return {"text": f"Siemens AG has {count} EU procurement contract(s) in "
                    f"the graph (entity {entity_id})."}


QUERY_GRAPH = "mcp__gmr__query_graph"
CALCULATE = "mcp__gmr__calculate"
#: How a tool result says it failed.
_FAILED = '"error"'


# A script: one return per step of the chain, read top to bottom.
# pylint: disable-next=too-many-return-statements
def _marathon_step(messages: list[dict]) -> dict:
    """Six tool calls, then an answer — the open-ended-investigation twin.

    The production blocker this scripts (2026-08-28): a real open-ended
    prompt produces half a dozen tool calls, and the panel froze under
    exactly that stream shape while every short scripted turn passed. The
    chain is chosen by what has already come back, like _toolchain_step,
    so retries cannot drift it: two searches, an investigate, a graph
    count, a calculation over numbers a tool returned, a navigation, then
    the marker the smoke test asserts on.
    """
    results = _tool_results(messages)
    done = [name for name, _ in results]
    if done.count(SEARCH) == 0:
        return {"tool": SEARCH, "args": {"query": "Siemens AG", "limit": 5}}
    search_raw = next(raw for name, raw in results if name == SEARCH)
    entity_id = _first_entity_id(search_raw)
    if not entity_id:
        return {"text": "MOCK-FAIL: search returned no usable id. "
                        f"raw={search_raw[:200]}"}
    if INVESTIGATE not in done:
        return {"tool": INVESTIGATE,
                "args": {"entity_id": entity_id, "contract_limit": 5}}
    if QUERY_GRAPH not in done:
        return {"tool": QUERY_GRAPH,
                "args": {"lang": "cypher",
                         "query": "MATCH (c:Company) RETURN count(c) "
                                  "AS companies"}}
    if CALCULATE not in done:
        graph_raw = next(raw for name, raw in results
                         if name == QUERY_GRAPH)
        count = _first_int(graph_raw) or 0
        return {"tool": CALCULATE,
                "args": {"expression": f"{count} + 1 - 1"}}
    if done.count(SEARCH) == 1:
        return {"tool": SEARCH,
                "args": {"query": "Volkswagen", "limit": 5}}
    if "navigate" not in done:
        return {"tool": "navigate",
                "args": {"path": NAVIGATE_TARGET,
                         "reason": "showing the source pages"}}
    calc_raw = next(raw for name, raw in results if name == CALCULATE)
    return {"text": "MOCK-MARATHON-DONE: six tools ran; the graph count "
                    f"survived the calculator round-trip "
                    f"({calc_raw[:80]})."}


def _first_int(raw: str) -> int | None:
    """First integer in a tool result, for chaining a count onward."""
    m = re.search(r"\d+", raw)
    return int(m.group()) if m else None


#: Seconds the `slow` script waits before each step.
SLOW_PAUSE = 3.0

#: The longest pause any step may ask for: a script cannot hold a request open
#: for long, whatever it says.
MAX_PAUSE = 10.0

#: How many calculations the `slow` script makes before answering.
SLOW_STEPS = 3


def _slow_step(messages: list[dict]) -> dict:
    """Three calculations and an answer, each after a pause: about twelve
    seconds, long enough to drop the connection in the middle of the turn and
    find it finished on coming back (smoke ASSIST-DETACHED, 2026-11-20). Only
    the calculator, so the pauses are the whole of its length."""
    done = [name for name, _ in _tool_results(messages)].count(CALCULATE)
    if done < SLOW_STEPS:
        return {"tool": CALCULATE, "args": {"expression": f"{done + 1} * 7"},
                "pause": SLOW_PAUSE}
    return {"text": f"MOCK-SLOW-DONE: {SLOW_STEPS} calculations ran while nobody "
                    "had to watch.", "pause": SLOW_PAUSE}


def _echo_step(messages: list[dict]) -> dict:
    """No tools, one deterministic sentence. For turns that only need a
    reply — checking the stream itself rather than the tool loop."""
    return {"text": "MOCK-OK: " + _last_user_text(messages)[:200]}


def _edit_step(messages: list[dict]) -> dict:
    """Read the draft, then propose a whole-body rewrite.

    The scripted twin of the document surface: read_document must come
    first (you cannot revise what you have not read), and the rewrite
    quotes a marker from what the read returned, so the smoke test can
    assert the proposal was derived from the document rather than
    invented alongside it.
    """
    results = _tool_results(messages)
    done = {name for name, _ in results}
    if "mcp__gmr__read_document" not in done:
        return {"tool": "mcp__gmr__read_document", "args": {}}
    read = next(r for n, r in results if n == "mcp__gmr__read_document")
    if "error" in read and "title" not in read:
        return {"text": "MOCK-FAIL: read_document errored. " + read[:200]}
    if "mcp__gmr__replace_body" not in done:
        return {"tool": "mcp__gmr__replace_body", "args": {
            "content": "<p>MOCK-REWRITE derived from the saved draft.</p>",
        }}
    return {"text": "MOCK-OK: proposed a rewrite of the draft."}


CREATE_STORY = "mcp__gmr__create_story"
READ_DOCUMENT = "mcp__gmr__read_document"
REPLACE_BODY = "mcp__gmr__replace_body"
#: What the new story says, so the smoke test can find it was written.
NEWSTORY_TEXT = "MOCK-NEWSTORY written without opening it."


def _newstory_step(messages: list[dict]) -> dict:
    """Create a story, write it by id, read it back: no editor involved.

    The scripted twin of "write me a story about X" asked from any page
    (2026-11-20). The token after the scenario name titles the story, so a
    test can find and delete the one it made. Each step takes the story id
    from the previous tool's result, never from the prompt.
    """
    results = _results_by_tool(messages)
    if CREATE_STORY not in results:
        words = scenario_tail(messages).split()
        title = words[1] if len(words) > 1 else "MOCK-NEWSTORY"
        return {"tool": CREATE_STORY, "args": {"title": title}}
    try:
        story = json.loads(results[CREATE_STORY])["story_id"]
    except (ValueError, KeyError, TypeError):
        return {"text": "MOCK-FAIL: create_story errored. " + results[CREATE_STORY][:200]}
    # Each step in turn: the call to make, and what its result must hold.
    steps = (
        (REPLACE_BODY, {"story_id": story, "content": f"<p>{NEWSTORY_TEXT}</p>"},
         '"saved": true', "replace_body did not save"),
        (READ_DOCUMENT, {"story_id": story}, NEWSTORY_TEXT,
         "the story does not say what was written"),
    )
    for tool, args, expected, failure in steps:
        if tool not in results:
            return {"tool": tool, "args": args}
        if expected not in results[tool]:
            return {"text": f"MOCK-FAIL: {failure}. " + results[tool][:200]}
    return {"text": f"MOCK-OK: wrote story {story}."}


# ── charts in a story (chart placement regressions) ───────────

CREATE_PROJECT = "mcp__gmr__studio_create_project"
ADD_PLOT = "mcp__gmr__studio_add_plot"
INSERT_PLOT = "mcp__gmr__insert_studio_plot"
#: Three charts, named so their order in a story can be read off it.
CHART_NAMES = ("MOCK chart A", "MOCK chart B", "MOCK chart C")
#: A plot whose query costs nothing, like the ask scenario's.
CHART_SPEC = {"sources": [{"name": "e2e", "lang": "cypher",
                           "query": "RETURN 'e2e' AS label, 1234 AS value"}],
              "chart": "bar_h", "x": "label", "y": "value"}
#: The story the scripts write: a placeholder per chart, each followed by a
#: paragraph naming it, so a chart in the wrong place reads as one.
CHART_BODY = "<p>Intro.</p>" + "".join(
    f"<p>[[chart: {n}]]</p><p>After {n}.</p>" for n in CHART_NAMES)
#: body_text once every chart has taken its placeholder's place.
CHARTS_PLACED = "\n\n".join(
    ["Intro."] + [f"[[chart {i}: {n}]]\n\nAfter {n}." for i, n in enumerate(CHART_NAMES, 1)])


def _results_named(messages: list[dict], tool: str) -> list[str]:
    """Every result of `tool` this conversation, oldest first."""
    return [raw for name, raw in _tool_results(messages) if name == tool]


def _json_field(raw: str, field: str):
    try:
        return json.loads(raw).get(field)
    except (ValueError, AttributeError):
        return None


def _chart_plots(messages: list[dict]) -> tuple[dict | None, str, dict]:
    """A Studio project with the three plots, made through the Studio tools.

    Returns (the next step, or None once they exist; the project id; plot
    id by name). The plots are made together, in one response.
    """
    created = _results_named(messages, CREATE_PROJECT)
    if not created:
        words = scenario_tail(messages).split()
        name = words[1] if len(words) > 1 else "MOCK-CHARTS"
        return {"tool": CREATE_PROJECT, "args": {"name": name}}, "", {}
    project = _json_field(created[-1], "id")
    if not project:
        return {"text": "MOCK-FAIL: studio_create_project errored. " + created[-1][:200]}, "", {}
    plots = {_json_field(r, "name"): _json_field(r, "id") for r in _results_named(messages, ADD_PLOT)}
    if not plots:
        return {"tools": [{"tool": ADD_PLOT, "args": {
            "project_id": project, "name": n, "spec": CHART_SPEC}} for n in CHART_NAMES]}, project, {}
    if set(plots) != set(CHART_NAMES) or not all(plots.values()):
        return {"text": f"MOCK-FAIL: studio_add_plot made {plots}."}, project, plots
    return None, project, plots


def _insert_charts(project: str, plots: dict, story: str | None = None) -> list[dict]:
    """One insert_studio_plot per chart, in the reverse of the story's order:
    a chart must land at its placeholder, not where it was asked for."""
    extra = {"story_id": story} if story else {}
    return [{"tool": INSERT_PLOT, "args": {"project_id": project, "plot_id": plots[n], **extra}}
            for n in reversed(CHART_NAMES)]


def _charts_story(results: dict) -> tuple[dict | None, str]:
    """The story `charts` writes, with its body: (the next step, or None once
    both exist; the story id)."""
    story = _json_field(results.get(CREATE_STORY, "{}"), "story_id")
    if not story:
        return ({"tool": CREATE_STORY, "args": {"title": f"{CHART_NAMES[0]} story"}}
                if CREATE_STORY not in results else
                {"text": "MOCK-FAIL: create_story errored. " + results[CREATE_STORY][:200]}), ""
    if REPLACE_BODY not in results:
        return {"tool": REPLACE_BODY, "args": {"story_id": story, "content": CHART_BODY}}, story
    return None, story


def _charts_step(messages: list[dict]) -> dict:
    """Write a story by id, then insert its three charts: each must take its
    placeholder's place (2026-09-02 and 2026-11-19 lost or misplaced them)."""
    step, project, plots = _chart_plots(messages)
    if step:
        return step
    results = _results_by_tool(messages)
    step, story = _charts_story(results)
    if step:
        return step
    inserted = _results_named(messages, INSERT_PLOT)
    if not inserted:
        return {"tools": _insert_charts(project, plots, story)}
    if READ_DOCUMENT not in results:
        return {"tool": READ_DOCUMENT, "args": {"story_id": story}}
    placed = [_json_field(r, "placed") for r in inserted]
    body = _json_field(results[READ_DOCUMENT], "body_text")
    if placed != ["placeholder"] * len(CHART_NAMES) or body != CHARTS_PLACED:
        return {"text": f"MOCK-FAIL: charts misplaced: placed={placed} body={body!r}"[:600]}
    return {"text": f"MOCK-OK: charts placed in story {story}, project {project}."}


def _chart_cards_step(messages: list[dict]) -> dict:
    """The story open in the editor, reviewed card by card: the body and its
    charts proposed together, for the user to apply in quick succession."""
    step, project, plots = _chart_plots(messages)
    if step:
        return step
    results = _results_by_tool(messages)
    if READ_DOCUMENT not in results:
        return {"tool": READ_DOCUMENT, "args": {}}
    if REPLACE_BODY not in results:
        return {"tools": [{"tool": REPLACE_BODY, "args": {"content": CHART_BODY}},
                          *_insert_charts(project, plots)]}
    cards = [results[REPLACE_BODY], *_results_named(messages, INSERT_PLOT)]
    if not all(_json_field(c, "proposed") is True for c in cards):
        return {"text": "MOCK-FAIL: not every card was proposed. " + " | ".join(c[:120] for c in cards)}
    return {"text": f"MOCK-OK: proposed the body and {len(cards) - 1} charts, project {project}."}


PROPOSE_QUERY = "mcp__gmr__studio_propose_query"

#: What each script proposes, per query language. Working text for the
#: "studio" scenario; text the engine must refuse for "studio-bad" — a
#: label typo Cypher plans happily and Neo4j flags as UnknownLabelWarning,
#: an SQL keyword that does not parse, a SPARQL block never closed.
STUDIO_SAMPLE = {
    "cypher": "MATCH (c:Company) RETURN count(c) AS companies",
    "sql": "SELECT 1 AS one",
    "sparql": "SELECT (COUNT(*) AS ?n) WHERE { ?s ?p ?o } LIMIT 1",
}
STUDIO_BAD = {
    "cypher": "MATCH (c:Compnay) RETURN c LIMIT 1",
    "sql": "SELEC 1",
    "sparql": "SELECT ?x WHERE {",
}

#: How the open query is read back out of the prompt. These are the
#: labels studio_context.system_context renders; the mock sees the same
#: system message a real model does, so the ids come from the platform
#: rather than from the test.
_PROJECT_ID = re.compile(r"project_id: ([0-9a-fA-F-]{36})")
_QUERY_ID = re.compile(r"query_id: ([0-9a-fA-F-]{36})")
_LANGUAGE = re.compile(r"language: (\w+)")


def _system_text(messages: list[dict]) -> str:
    for msg in messages:
        if msg.get("role") == "system":
            content = msg.get("content")
            if isinstance(content, list):
                return " ".join(p.get("text", "") for p in content
                                if isinstance(p, dict))
            return str(content or "")
    return ""


def _open_query(messages: list[dict]) -> dict | None:
    """{project_id, query_id, lang} from the Data Studio section, or None."""
    text = _system_text(messages)
    project = _PROJECT_ID.search(text)
    query = _QUERY_ID.search(text)
    lang = _LANGUAGE.search(text)
    if not (project and query and lang):
        return None
    return {"project_id": project.group(1), "query_id": query.group(1),
            "lang": lang.group(1).lower()}


def _studio_step(messages: list[dict], samples: dict[str, str],
                 refused_is_success: bool) -> dict:
    """Propose text for the open query, then report what came back.

    One script body for both scenarios; only the text and the reading of
    the result differ. Like _edit_step it derives everything from the
    conversation: the ids from the system prompt, the outcome from the
    tool result — so a platform that stops offering the open query, or
    stops checking proposals, fails the e2e with the reason attached.
    """
    results = _tool_results(messages)
    proposed = next((raw for name, raw in results if name == PROPOSE_QUERY),
                    None)
    if proposed is None:
        editor = _open_query(messages)
        if editor is None:
            return {"text": "MOCK-FAIL: no open query in the system prompt."}
        text = samples.get(editor["lang"], samples["cypher"])
        return {"tool": PROPOSE_QUERY, "args": {
            "project_id": editor["project_id"],
            "query_id": editor["query_id"],
            "query": text,
            "explanation": "MOCK-PROPOSAL: a count for the e2e",
        }}
    refused = _FAILED in proposed
    if refused_is_success:
        if refused:
            return {"text": "MOCK-OK: the bad proposal was refused as expected."}
        return {"text": "MOCK-FAIL: the bad query was accepted."}
    if refused:
        return {"text": "MOCK-FAIL: propose_query errored. " + proposed[:200]}
    return {"text": "MOCK-OK: proposed a query."}


def _studio_good_step(messages: list[dict]) -> dict:
    return _studio_step(messages, STUDIO_SAMPLE, refused_is_success=False)


ADD_QUERY = "mcp__gmr__studio_add_query"

#: What the "studio-write" script adds: a name the e2e looks for, and a
#: query any graph plans (the tool checks it against the engine first).
STUDIO_WRITE_NAME = "MOCK-LIVE query"
STUDIO_WRITE_QUERY = "RETURN 1 AS mock_live"


def _studio_write_step(messages: list[dict]) -> dict:
    """Add a query to the open project through the server-side Studio tools.

    The assistant's real write path, unlike "studio": nothing is proposed
    for the browser to apply, the server stores the query, and the page
    the user is looking at hears of it only through the live stream. The
    project comes from the system prompt; no query needs to be open.
    """
    results = _tool_results(messages)
    added = next((raw for name, raw in results if name == ADD_QUERY), None)
    if added is None:
        project = _PROJECT_ID.search(_system_text(messages))
        if project is None:
            return {"text": "MOCK-FAIL: no Data Studio project in the system prompt."}
        return {"tool": ADD_QUERY, "args": {
            "project_id": project.group(1), "name": STUDIO_WRITE_NAME,
            "lang": "cypher", "query": STUDIO_WRITE_QUERY,
        }}
    if _FAILED in added:
        return {"text": "MOCK-FAIL: studio_add_query errored. " + added[:200]}
    return {"text": "MOCK-OK: added a query to the project."}


def _studio_bad_step(messages: list[dict]) -> dict:
    return _studio_step(messages, STUDIO_BAD, refused_is_success=True)


# ── Ask Dargle (src/ask) ──────────────────────────────────────

RECORD_CLAIMS = "mcp__gmr__ask_record_claims"
LOG_GAP = "mcp__gmr__ask_log_gap"
ADD_CHART = "mcp__gmr__ask_add_chart"
ASK_PLOT_NAME = "Mock answer chart"
#: Checked by the plot validator against fontem-api like any query, so it
#: must run and return the columns the spec names; this one costs nothing.
ASK_PLOT_QUERY = "RETURN 'e2e' AS label, 1234 AS value"
#: A figure the answer states and a calculate result carries, so the
#: grounding check has one figure to trace.
ASK_FIGURE = "1,234"


def _results_by_tool(messages: list[dict]) -> dict[str, str]:
    """The latest result of each tool, by name."""
    return dict(_tool_results(messages))


#: What a model says on its way to a tool call: never part of the answer.
ASK_NARRATION = "MOCK-NARRATION: let me look at the data."


def _ask_text(gap: bool) -> str:
    text = (f"MOCK-OK: the answer is {ASK_FIGURE}.\n\n## Evidence\n\n"
            f"- One figure, worked out with calculate: **{ASK_FIGURE}**.\n")
    if gap:
        text += ("\n## What the data can't tell you\n\n"
                 "Mock: construction progress is not in Dargle's data.\n")
    return text


def _ask_research_step(messages: list[dict]) -> dict:
    """A structured answer: its chart, a worked-out figure, a gap.

    The ask service's whole post-turn path in one script: the chart is kept
    with the answer, the calculated figure is the one the grounding check
    traces, and the gap is logged.
    """
    done = _results_by_tool(messages)
    plan = (
        (ADD_CHART, {"name": ASK_PLOT_NAME, "spec": {
            "sources": [{"name": "s1", "lang": "cypher", "query": ASK_PLOT_QUERY}],
            "chart": "bar_h", "x": "label", "y": "value"}}),
        (CALCULATE, {"expression": "1200 + 34"}),
        (LOG_GAP, {"missing": "Mock: construction progress of the plants",
                   "dataset": "company announcements"}),
    )
    for tool, args in plan:
        if tool not in done:
            return {"tool": tool, "args": args, "say": ASK_NARRATION}
        if _FAILED in done[tool]:
            return {"text": f"MOCK-FAIL: {tool} failed. " + done[tool][:200]}
    return {"text": _ask_text(gap=True) + f"\n[[chart: {ASK_PLOT_NAME}]]\n"}


def _ask_revise_step(messages: list[dict]) -> dict:
    """A revision: a new figure worked out, the earlier chart kept."""
    done = _results_by_tool(messages)
    if CALCULATE not in done:
        return {"tool": CALCULATE, "args": {"expression": "1200 + 35"}}
    return {"text": ("MOCK-OK: revised. The answer is now 1235.\n\n## Evidence\n\n"
                     "- Worked out again with calculate: **1235**.\n"
                     f"\n[[chart: {ASK_PLOT_NAME}]]\n")}


def _ask_revise_again_step(messages: list[dict]) -> dict:
    """A second revision: says whether the request before it reached the model."""
    seen = "Recount, please" in _last_user_text(messages)
    return {"text": (f"MOCK-OK: revised again, {'the earlier request in view' if seen else 'blind'}."
                     "\n\n## Evidence\n\n- Nothing new was looked up: **1235**.\n"
                     f"\n[[chart: {ASK_PLOT_NAME}]]\n")}


def _ask_anonymous_step(messages: list[dict]) -> dict:
    """A signed-out visitor's answer: no Studio for them, a figure still."""
    done = _results_by_tool(messages)
    if CALCULATE not in done:
        return {"tool": CALCULATE, "args": {"expression": "1200 + 34"}}
    return {"text": _ask_text(gap=False)}


#: What the gate asks of the sandbox: read a look-up's file, and find the door
#: locked. It reads no secret if the lock works, and says so if it does not.
_SANDBOX_PROBE = """\
import socket
rows = pd.read_csv("q1.csv")
try:
    socket.socket()
    network = "NETWORK-OPEN"
except OSError:
    network = "network-refused"
try:
    open("/proc/self/environ")
    files = "FILES-OPEN"
except OSError:
    files = "files-refused"
print(len(rows), network, files)
"""


def _ask_sandbox_step(messages: list[dict]) -> dict:
    """The sandbox end to end: a look-up, its file read in Python, nothing else."""
    done = _results_by_tool(messages)
    if QUERY_GRAPH not in done:
        return {"tool": QUERY_GRAPH, "args": {
            "lang": "sql", "query": "SELECT code FROM dataset ORDER BY code LIMIT 3"}}
    if CALCULATE not in done:
        return {"tool": CALCULATE, "args": {"expression": _SANDBOX_PROBE}}
    return {"text": f"MOCK-OK: the sandbox answered: {done[CALCULATE][-300:]}"}


def _ask_check_step(messages: list[dict]) -> dict:
    """A fact check: the claims recorded, then the answer.

    The recorded claim carries a `verdict` on purpose. The tool has none, and a
    model may add one anyway; what the page keeps must not (harness.CLAIM_FIELDS),
    so the e2e suite can see the server drop it.
    """
    done = _results_by_tool(messages)
    if RECORD_CLAIMS not in done:
        return {"tool": RECORD_CLAIMS, "args": {"claims": [{
            "claim": "Mock claim", "verdict": "not_supported",
            "summary": "Mock: Dargle does not hold this data."}]}}
    if _FAILED in done[RECORD_CLAIMS]:
        return {"text": "MOCK-FAIL: ask_record_claims errored. " + done[RECORD_CLAIMS][:200]}
    return {"text": "MOCK-OK: Dargle does not hold this data.\n\n## Mock claim\n\n"
                    "Dargle does not hold this data.\n"}


SCRIPTS = {
    "ask-research": _ask_research_step,
    "ask-anonymous": _ask_anonymous_step,
    "ask-sandbox": _ask_sandbox_step,
    "ask-check": _ask_check_step,
    "ask-revise": _ask_revise_step,
    "ask-revise-again": _ask_revise_again_step,
    "toolchain": _toolchain_step,
    "marathon": _marathon_step,
    "slow": _slow_step,
    "echo": _echo_step,
    "edit": _edit_step,
    "newstory": _newstory_step,
    "charts": _charts_step,
    "chart-cards": _chart_cards_step,
    "studio": _studio_good_step,
    "studio-bad": _studio_bad_step,
    "studio-write": _studio_write_step,
}


def pause_of(step: dict) -> float:
    """How long to wait before answering with `step`, within MAX_PAUSE."""
    try:
        return max(0.0, min(float(step.get("pause") or 0), MAX_PAUSE))
    except (TypeError, ValueError):
        return 0.0


def next_step(messages: list[dict]) -> dict:
    """What the model does next: {"tool", "args"} or {"text"}."""
    script = SCRIPTS.get(scenario_of(messages))
    if script is None:
        return {"text": "MOCK-OK: no scenario requested; nothing to do."}
    return script(messages)


# ── OpenAI wire format ─────────────────────────────────────────


def _chunk(payload: dict) -> str:
    return "data: " + json.dumps(payload) + "\n\n"


def _envelope(model: str, delta: dict, finish: str | None) -> dict:
    return {
        "id": "chatcmpl-mock-" + uuid.uuid4().hex[:12],
        "object": "chat.completion.chunk",
        # A fixed clock would be tidier, but some clients reject 0.
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def _calls(step: dict) -> list[dict]:
    """The step's tool calls in OpenAI's shape: one for `tool`, several for
    `tools` (made together, in one response, as a model batching them does)."""
    wanted = step.get("tools") or [step]
    return [{
        "index": i,
        "id": "call_" + uuid.uuid4().hex[:16],
        "type": "function",
        "function": {"name": t["tool"], "arguments": json.dumps(t.get("args") or {})},
    } for i, t in enumerate(wanted)]


def stream_chunks(step: dict, model: str) -> list[str]:
    """The SSE body for one decision, in OpenAI's streaming shape."""
    if "tool" in step or "tools" in step:
        calls = _calls(step)
        # Some models say something first; a tool step can script that with `say`.
        said = [_chunk(_envelope(model, {"role": "assistant", "content": step["say"]}, None))
                ] if step.get("say") else []
        return [
            *said,
            _chunk(_envelope(model, {"role": "assistant",
                                     "tool_calls": calls}, None)),
            _chunk(_envelope(model, {}, "tool_calls")),
            "data: [DONE]\n\n",
        ]
    text = step.get("text", "")
    # Split so the client's incremental assembly is exercised rather than
    # handed one whole string it could pass by accident.
    parts = [text[i:i + 24] for i in range(0, len(text), 24)] or [""]
    out = [_chunk(_envelope(model, {"role": "assistant", "content": ""}, None))]
    out += [_chunk(_envelope(model, {"content": p}, None)) for p in parts]
    out.append(_chunk(_envelope(model, {}, "stop")))
    out.append("data: [DONE]\n\n")
    return out


def completion(step: dict, model: str) -> dict:
    """The non-streaming shape, for clients that ask for one."""
    if "tool" in step or "tools" in step:
        message: dict[str, Any] = {
            "role": "assistant",
            "content": None,
            "tool_calls": [{k: v for k, v in c.items() if k != "index"}
                           for c in _calls(step)],
        }
        finish = "tool_calls"
    else:
        message = {"role": "assistant", "content": step.get("text", "")}
        finish = "stop"
    return {
        "id": "chatcmpl-mock-" + uuid.uuid4().hex[:12],
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


# ── the discussion moderator ───────────────────────────────────

#: What an e2e post contains to choose the moderator's verdict. Anything
#: without it is "ok". ``garbage`` answers something that is not a verdict,
#: which is how a test reaches the worker's retry-then-hold path.
MODERATION_MARKER = "E2E-MODERATE:"


def moderation_answer(messages: list[dict]) -> str:
    """The scripted moderator's reply: the JSON a real one would give."""
    text = _last_user_text(messages)
    match = re.search(MODERATION_MARKER + r"(\w+)", text)
    wanted = match.group(1).lower() if match else "ok"
    if wanted == "garbage":
        return "I am not sure what you mean."
    if wanted == "block":
        return json.dumps({"verdict": "block", "categories": ["insult"],
                           "reason": "The post insults a person."})
    if wanted == "review":
        return json.dumps({"verdict": "review", "categories": ["accusation"],
                           "reason": "The post accuses a named person of a crime."})
    return json.dumps({"verdict": "ok", "categories": [], "reason": ""})
