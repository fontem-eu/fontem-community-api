# pylint: disable=too-many-arguments,too-many-positional-arguments
# pylint: disable=too-many-locals
"""A third assistant executor, built on PydanticAI's agent loop.

Sits behind ``ASSISTANT_ENGINE=pydantic-ai`` and satisfies the same
``ProxyClient`` protocol as the native client and the LangGraph one:
``stream(payload)`` yields whole SSE event blocks. Nothing above it can tell
which engine ran the turn, so the three are directly comparable on the same
battery instead of on opinion.

Shared with the other two rather than reimplemented: the tool schemas and
their per-turn ordering (``engine_tools.turn_tool_specs``), the tool executor
with its fontem-api quirks, and the per-turn tool-result budget. What differs
is only who drives the loop.

Two things this path does NOT carry, both worth knowing before switching it
on anywhere that matters:

  * Forced continuation. The native loop notices a turn that stalls
    mid-chain -- searched, named some entities, then began summarising
    instead of investigating -- and pushes it onward with
    ``tool_choice="required"``, twice at most. Measured on Qwen3-4B: 5 turns
    in 21 continue unprompted, 18 in 21 when pushed. PydanticAI ends the run
    when the model stops calling tools, as LangGraph does.
  * A credential path. Turns spending the caller's own provider key are
    handed back to the native client rather than being quietly rerouted to
    the platform's local model.

What it does bring that the others do not: tool arguments are validated
against their JSON schema before the tool runs, so a malformed call becomes
a retry with an error the model can read rather than an exception mid-turn.
"""
from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import AsyncIterator

import httpx

from src.assistant import (
    context_budget,
    engine_tools,
    local_models,
    tool_budget,
    tool_runtime,
    tool_trace,
)
from src.assistant.engine_tools import allowed_tools_for
from src.assistant.tool_runtime import (
    _DEFAULT_GMR_API,
    _sse,
    _system_prompt_with_today,
    resolve_route,
    ToolRuntime,
)
from src.assistant.language import _language_directive
from src.assistant.turn_steps import DEFAULT_STEPS, SENT_BACK

logger = logging.getLogger(__name__)

#: The run's hard ceiling for a turn on the default budget (turn_steps.py).
REQUEST_LIMIT = DEFAULT_STEPS.request_limit

#: How a model writes out a tool call as text. Told to answer, a model can still
#: do it (turn_steps.py has how that looked), and nobody should read it.
TOOL_MARKUP = ("]<]minimax[>[", "<minimax:tool_call", "<tool_call", "<invoke name=",
               "<|tool_call", "[TOOL_CALLS]")

#: What the reader sees when even the hard ceiling is reached: an answer
#: bubble that says what happened, rather than an error in its place.
BUDGET_SPENT_REPLY = (
    "I could not finish this answer within the steps one turn allows. "
    "Please ask again, more narrowly, or split the question."
)

_LONGEST_MARKUP = max(len(m) for m in TOOL_MARKUP)

ENGINE_ENV = "ASSISTANT_ENGINE"
ENGINE_NAME = "pydantic-ai"


def drain_traces(traced: list | None) -> list[str]:
    """SSE events for tool calls that finished since the last check.

    Same arrangement as drain_navigations, and for the same reason: the tool
    closures cannot yield. Popping rather than reading matters — a queue read
    twice draws the bubble twice.
    """
    if not traced:
        return []
    out = []
    while traced:
        out.append(_sse(tool_trace.EVENT, traced.pop(0)))
    return out


def drain_whole_events(traced: list | None) -> list[str]:
    """The finished SSE events among the traces: see `_require_tools`."""
    if not traced:
        return []
    whole = [item for item in traced if isinstance(item, str)]
    traced[:] = [item for item in traced if not isinstance(item, str)]
    return whole


def drain_navigations(pending_nav: list | None) -> list[str]:
    """SSE events for navigations queued since the last check.

    Separate from the tool closures because they cannot yield: they append
    the emit and this drains it. Popping rather than reading matters — a
    queue read twice navigates twice.
    """
    if not pending_nav:
        return []
    out = []
    while pending_nav:
        out.append(_sse("navigate", pending_nav.pop(0)))
    return out


def engine_selected() -> bool:
    """True when the deployment asked for this executor."""
    return os.environ.get(ENGINE_ENV, "").strip().lower() == ENGINE_NAME


class PydanticAIUnavailable(RuntimeError):
    """pydantic-ai is not importable, or too old for the API used here."""


def _limits_api():
    """pydantic-ai's UsageLimits and the errors that mean a turn spent its
    budget, or (None, None, None) where it is not importable (the stream
    then reports that on its own)."""
    try:
        # pylint: disable=import-outside-toplevel
        from pydantic_ai.exceptions import UnexpectedModelBehavior, UsageLimitExceeded
        from pydantic_ai.usage import UsageLimits
    except ImportError:                             # pragma: no cover - env
        return None, None, None
    return UsageLimits, UsageLimitExceeded, UnexpectedModelBehavior


def _log_turn(state: dict, start: float, spent: bool) -> None:
    """One line per turn: what it cost and how it ended. Without it a gate
    that waited 200 s on a turn could not say whether the model looped,
    generated without end, or never got the request."""
    if spent:
        outcome = "request limit reached"
    elif state["text_len"]:
        outcome = "answered"
    else:
        outcome = "no answer"
    logger.info(
        "assistant turn: %d tool calls, %d in / %d out tokens, %.1f s, %s",
        state["tool_calls"], state["usage"]["input_tokens"],
        state["usage"]["output_tokens"], time.time() - start, outcome)


#: The default budget's hook, for a turn or a test that builds its own tools.
close_when_spent = DEFAULT_STEPS.prepare


def budget_spent(exc: Exception, limit_exceeded, unexpected) -> bool:
    """Whether a run ended because the turn ran out of room: the request
    limit, or a model that kept calling a tool it was no longer offered
    until pydantic-ai's retries ran out. Any other model misbehaviour is
    still an error."""
    if limit_exceeded is not None and isinstance(exc, limit_exceeded):
        return True
    return (unexpected is not None and isinstance(exc, unexpected)
            and "exceeded max retries" in str(exc))


class MarkupGate:
    """Lets a text part through until it starts writing out a tool call.

    Streamed, so the end of each piece is held back while it could still be the
    start of a marker. Whatever follows a marker in that part is dropped: the
    model has stopped talking to the reader.
    """

    def __init__(self) -> None:
        self._held = ""
        self._shut = False

    def feed(self, text: str) -> str:
        if self._shut:
            return ""
        buffer = self._held + text
        found = [i for i in (buffer.find(m) for m in TOOL_MARKUP) if i >= 0]
        if found:
            self._held, self._shut = "", True
            return buffer[:min(found)].rstrip()
        keep = next((n for n in range(min(len(buffer), _LONGEST_MARKUP), 0, -1)
                     if any(m.startswith(buffer[-n:]) for m in TOOL_MARKUP)), 0)
        self._held = buffer[-keep:] if keep else ""
        return buffer[:-keep] if keep else buffer

    def flush(self) -> str:
        """The part is over: what was held back was only text after all."""
        held, self._held = self._held, ""
        return held

    def next_part(self) -> str:
        """A new part starts open. Returns what the last one still held."""
        self._shut = False
        return self.flush()


def _usage_counts(usage) -> dict:
    """The token counts of a pydantic-ai usage object, in our SSE vocabulary."""
    return {
        "input_tokens": getattr(usage, "input_tokens", 0) or 0,
        "output_tokens": getattr(usage, "output_tokens", 0) or 0,
        "cached_tokens": getattr(usage, "cache_read_tokens", 0) or 0,
    }


def _usage_settings(route) -> dict:
    """A provider that puts the running total in every chunk of a stream, asked or
    not (Nebius did), has pydantic-ai add those up unless told they are running
    totals: stored counts were ~18x too high, which nothing noticed while they were
    only displayed. Only where HOSTED_LLM_CONTINUOUS_USAGE says the hosted provider
    does it: OpenAI refuses the option this also sends, and Verda reports usage
    once, at the end."""
    base = local_models.hosted_base_url()
    if (local_models.continuous_usage() and base
            and route.base_url.rstrip("/") == base):
        return {"openai_continuous_usage_stats": True}
    return {}


def _stage_notices(steps, live_usage: dict):
    """A capability that tells the model each stage's directive, once.

    As the last message of the request, not as an instruction: MiniMax ignored
    the same words as a system message, and kept calling closed tools. Imported
    here for the reason `_import_pydantic_ai` is lazy.

    It also keeps hold of the run's usage. A run stopped by its budget or an error
    returns no result to read the usage from, and those tokens were still spent.
    """
    from pydantic_ai.capabilities import AbstractCapability  # pylint: disable=import-outside-toplevel

    class StageNotices(AbstractCapability):
        """See `_stage_notices`."""

        async def before_model_request(self, ctx, request_context):
            live_usage["usage"] = ctx.usage
            notice = steps.directive(ctx)
            told = any(getattr(part, "content", None) == notice
                       for message in ctx.messages
                       for part in getattr(message, "parts", ()))
            if notice and not told:
                ctx.enqueue(notice)
            return request_context

    return StageNotices()


def _require_tools(agent, steps, traced: list | None = None) -> None:
    """Send a model whose reply is not finished back, once for each reason.

    What it wrote has already gone out, so the stream says it was sent back
    (`traced` is drained into the stream): what it writes next is not a
    continuation of it.
    """
    if not steps.required_tools and not steps.reply_checks:
        return
    from pydantic_ai import ModelRetry  # pylint: disable=import-outside-toplevel

    told: list = []

    def check(ctx, text):
        for reason, notice in steps.unfinished(ctx, text):
            if reason not in told:
                told.append(reason)
                if traced is not None:
                    traced.append(_sse("status", {"phase": SENT_BACK}))
                raise ModelRetry(notice)
        return text
    agent.output_validator(check)


def _reply_ceiling(payload: dict, system: str, message: str) -> int:
    """How many tokens this turn may generate.

    The model's own `reply_max_tokens` — 8k for a direct answerer, 32k for
    a reasoning model whose thinking is spent before the first answer
    token — but never more than the window has left after the prompt.

    The subtraction matters on the small local models: qwen3-4b has 32k of
    context, so handing it a flat 8k ceiling on top of a long conversation
    asks for tokens that do not exist, and llama.cpp answers that with a
    400 rather than a short reply. Characters-per-token uses the same
    deliberately pessimistic 3 as context_budget, for the same reason:
    being wrong high overflows the window, being wrong low only shortens
    a reply nobody was going to reach.

    A caller that knows its answer is short says so with `max_tokens`: the
    conversation summary is capped at 2,000 characters, but without its own
    ceiling the 1.7B was handed 8,000 tokens and once generated 4,487 of
    them (200 s, before the user's turn even began; ASSIST-22 in attest
    23306) only for the cap to cut them afterwards.
    """
    model = local_models.resolve(payload.get("local_model_id"))
    prompt_chars = len(system or "") + len(message or "")
    for m in payload.get("history") or []:
        prompt_chars += len(str(m.get("content") or ""))
    spent = prompt_chars // context_budget.CHARS_PER_TOKEN
    room = model.context_tokens - spent - 512      # 512: same safety margin
    ceiling = max(512, min(model.reply_max_tokens, room))
    asked = payload.get("max_tokens")
    return min(ceiling, int(asked)) if asked else ceiling


def _import_pydantic_ai():
    """Import lazily and name the failure.

    Deferred so a deployment on another engine never pays for it, and so a
    missing dependency surfaces as a legible error on the turn that needed
    it rather than as an ImportError at app start that takes the service
    down with it.
    """
    try:
        # pylint: disable=import-outside-toplevel
        from pydantic_ai import Agent
        from pydantic_ai.models.openai import OpenAIChatModel
        from pydantic_ai.providers.openai import OpenAIProvider
        from pydantic_ai.settings import ModelSettings
        from pydantic_ai.tools import Tool
    except ImportError as exc:                      # pragma: no cover - env
        raise PydanticAIUnavailable(str(exc)) from exc
    return Agent, OpenAIChatModel, OpenAIProvider, Tool, ModelSettings


class PydanticAIProxyClient:
    """ProxyClient built on ``pydantic_ai.Agent``."""

    def __init__(self, *, model: str = "",
                 gmr_api_url: str = _DEFAULT_GMR_API,
                 local_url: str = "", local_model: str = "",
                 mock_url: str = "") -> None:
        self._tools = ToolRuntime(gmr_api_url=gmr_api_url)
        # No platform key: a turn either carries the caller's own
        # credential or is answered by the cluster-local model. The
        # decommissioned loop ended with "else spend the platform
        # key", which moved the bill without telling anybody.
        self._model = model
        self._gmr_api_url = gmr_api_url
        self._local_url = local_url
        self._local_model = local_model
        self._mock_url = mock_url

    @staticmethod
    def _drain_navigations(pending_nav: list) -> list[str]:
        return drain_navigations(pending_nav)

    def _build_tools(self, client: httpx.AsyncClient, tool_cls,
                     specs: list[dict], nav_routes: list, budget: list[int],
                     studio, pending_nav: list, name_cache: dict,
                     traced: list,
                     ctx: tool_runtime.ToolTurnContext | None = None,
                     steps=DEFAULT_STEPS):
        """Wrap our JSON-schema tools over the shared executor.

        ``Tool.from_schema`` takes the schema as-is, so the model sees exactly
        the descriptions the other engines send — the wording of those has
        been tuned against real failures and must not be paraphrased here.
        """
        c = ctx or tool_runtime.ToolTurnContext()
        tools = []
        for spec in specs:
            fn = spec["function"]
            name = fn["name"]

            async def run(_name=name, **kwargs):
                # Serialized per turn: a fanning-out model runs several of
                # these closures concurrently, and studio/doc ops (plus the
                # authz audit inside them) all touch the request-scoped
                # AsyncSession, which corrupts its own state under
                # concurrent use — a production stream died two seconds
                # into a turn from exactly that (2026-08-28). DB work is
                # milliseconds; correctness wins over fan-out here.
                async def _dispatch():
                    capped, _raw_len = await self._tools.dispatch(
                        client, _name, kwargs,
                        studio=studio, doc=c.doc, nav_routes=nav_routes,
                        pending_nav=pending_nav, budget=budget,
                        name_cache=name_cache, traced=traced,
                        audit=c.audit, allowed=c.allowed,
                        studio_editor=c.studio_editor, message=c.message,
                    )
                    return capped
                if c.turn_lock is not None:
                    async with c.turn_lock:
                        return await _dispatch()
                return await _dispatch()

            tool = tool_cls.from_schema(
                function=run, name=name, description=fn["description"],
                json_schema=fn["parameters"],
            )
            # from_schema takes no `prepare`; the Tool it builds has one.
            tool.prepare = steps.prepare
            # Never strict. Left unset, PydanticAI makes a tool strict when its
            # schema happens to qualify (and rewrites that schema), so a turn's
            # tools went out part strict, part not, which DeepSeek V4.1 Flash
            # 1214 refuses outright: every turn failed on it (2026-12-17).
            tool.strict = False
            tools.append(tool)
        return tools

    async def stream(self, payload: dict) -> AsyncIterator[str]:
        """Run one turn through PydanticAI, emitting the native SSE contract."""
        start = time.time()
        message = payload.get("message", "")
        if not message:
            yield _sse("error", {"error": "Missing message"})
            return

        # Never silently reroute a turn spending the caller's own key: this
        # executor has no credential path, and a different model on someone
        # else's bill is not a detail to discover from an invoice.
        # A turn spending the caller's own key used to be handed to the
        # hand-written loop. That loop is gone, so it is served here — which
        # also fixes it: the old path sent every provider's key to Mistral's
        # URL, so an OpenAI key could only ever come back 401.
        route, route_error = resolve_route(
            payload.get("credential"),
            local_url=self._local_url,
            local_model_id=payload.get("local_model_id") or self._local_model,
            default_model=self._model,
            mock_url=self._mock_url,
        )
        if route is None:
            yield _sse("error", {"error": route_error})
            yield _sse("done", {})
            return

        try:
            (agent_cls, model_cls, provider_cls, tool_cls,
             settings_cls) = _import_pydantic_ai()
        except PydanticAIUnavailable as exc:
            yield _sse("error", {"error": f"pydantic-ai engine unavailable: {exc}",
                                  "code": "assistant_unavailable"})
            yield _sse("done", {})
            return

        system = _system_prompt_with_today(payload.get("system", ""))
        # Answer in the user's language. The hand-written loop did this and
        # neither framework executor ever did, so switching production to
        # this engine silently made the assistant reply in English to a
        # Portuguese reader.
        language = _language_directive(payload.get("locale"))
        if language:
            system = system.rstrip() + language
        nav = payload.get("nav") or {}
        nav_routes = nav.get("routes") or []
        anonymous = bool(payload.get("anonymous"))
        # The turn's stories: what the tools act on, and what decides which
        # edits are cards. Never a signed-out visitor's.
        doc = None if anonymous else payload.get("doc_ops")
        # The query open in the Data Studio editor, when the service bound
        # one: the Studio's own editing surface, gating propose_query the
        # way has_editor gates the document verbs.
        studio_editor = engine_tools.studio_editor_for(payload, anonymous=anonymous)

        # Paired with the line at the end of the turn: a turn that stalls is
        # placed before this engine (no start line), inside it (a start line,
        # no model request in llama-server's log), or in the model. ASSIST-20
        # once waited 447 s with no model request and nothing to say where.
        logger.info("assistant turn started: model %s", route.model)
        yield _sse("status", {"phase": "connecting",
                              "detail": "Starting assistant...", "elapsed": 0})
        live_usage: dict = {}
        try:
            async with httpx.AsyncClient(timeout=300.0) as client:
                specs = await engine_tools.tool_specs_for(
                    client, self._gmr_api_url, payload)
                # Sized by the service to the answering model's context; the
                # constant is only the floor for payloads that predate the
                # field (and the anonymous turn, which never sets it).
                budget = tool_budget.new_turn_budget(
                    payload.get("tool_chars")
                    or tool_budget.MAX_TOOL_RESULT_CHARS_PER_TURN,
                    python=not engine_tools.compact_for(payload))
                # Navigate emits queue here; the tool closures cannot yield.
                pending_nav: list = []
                # One dict, shared by the tool closures that fill it and the
                # status events that read it.
                name_cache: dict[str, str] = {}
                # Traces queue here for the same reason navigations do: the
                # tool closures cannot yield.
                traced: list = []
                steps = payload.get("steps") or DEFAULT_STEPS
                tools = self._build_tools(
                    client, tool_cls, specs, nav_routes, budget,
                    None if anonymous else payload.get("studio_ops"),
                    pending_nav, name_cache, traced,
                    ctx=tool_runtime.ToolTurnContext(
                        allowed=allowed_tools_for(payload),
                        doc=doc,
                        turn_lock=payload.get("turn_lock"),
                        studio_editor=studio_editor,
                        message=message,
                    ),
                    steps=steps,
                )
                # The name the SERVER serves, not the id we store. The
                # production agent runs in router mode and answers to
                # "qwen3-4b-q4_k_m"; asking it for "qwen3-4b" is a 400 that
                # took the assistant down when the LangGraph executor was
                # first switched on.
                # `api_key="none"` rather than "" for the local server:
                # the OpenAI client refuses to construct without one, and
                # the cluster-local server ignores it.
                model = model_cls(route.model, provider=provider_cls(
                    base_url=route.base_url,
                    api_key=route.api_key or "none"))
                # A ceiling we chose, rather than whatever the provider
                # defaults to. Without one, pydantic-ai reports a truncated
                # reply as "Model token limit (provider default) exceeded
                # before any response was generated" — a message that names
                # no number because we sent none, on a turn the author
                # cannot get back.
                #
                # Capped against what the window can still hold: max_tokens
                # is output on top of the prompt, so a generous constant on
                # a 32k model with a long thread asks for more than exists.
                agent = agent_cls(
                    model, system_prompt=system, tools=tools,
                    capabilities=[_stage_notices(steps, live_usage)], retries=steps.retries,
                    model_settings=settings_cls(
                        max_tokens=_reply_ceiling(payload, system, message),
                        **_usage_settings(route)),
                )
                _require_tools(agent, steps, traced)
                async for event in self._run(
                    agent, message, start, pending_nav, name_cache, traced,
                    request_limit=steps.request_limit, live_usage=live_usage,
                    doc=doc,
                ):
                    yield event
        except (httpx.HTTPError, ValueError, TypeError, KeyError,
                RuntimeError) as exc:
            yield _sse("error", {"error": f"{type(exc).__name__}: {exc}",
                                  "code": "assistant_failed"})
        except Exception as exc:  # pylint: disable=broad-exception-caught
            # Anything not anticipated above used to escape this generator
            # and close the SSE stream with no error event and no log — a
            # mid-answer cut the panel rendered as the model just stopping
            # (2026-08-28: a SQLAlchemy session-state error did exactly
            # this). At the stream boundary, unexpected means "tell the
            # client and log loudly", never "vanish".
            logger.exception("pydantic-ai stream died unexpectedly")
            yield _sse("error", {"error": f"{type(exc).__name__}: {exc}",
                                  "code": "assistant_failed"})
        yield _sse("done", {})

    async def _run(self, agent, message: str, start: float,
                   pending_nav: list | None = None,
                   name_cache: dict | None = None,
                   traced: list | None = None,
                   request_limit: int = REQUEST_LIMIT,
                   live_usage: dict | None = None,
                   doc=None) -> AsyncIterator[str]:
        """Translate PydanticAI's event stream into our SSE vocabulary.

        The per-event decision lives in `_translate`, flat, rather than as a
        branch chain nested inside this loop -- same behaviour, but readable
        without holding the loop state in your head.
        """
        state = {"streaming": False, "text_len": 0, "tool_calls": 0,
                 "name_cache": name_cache if name_cache is not None else {},
                 "usage": _usage_counts(None),
                 "gate": MarkupGate(), "request_limit": request_limit,
                 # Which edits are cards: see tool_runtime.tool_use_status.
                 "doc": doc,
                 # The run's usage as it grows, for `_usage_so_far`.
                 "live_usage": live_usage}
        _, limit_exceeded, unexpected = _limits_api()
        spent = False
        try:
            async for out in self._events(agent, message, state, start,
                                          pending_nav, traced):
                yield out
        except Exception as exc:  # pylint: disable=broad-exception-caught
            # A run that ended this way has no result to read the usage from, and
            # its tokens were still paid for.
            if live_usage:
                state["usage"] = _usage_counts(live_usage["usage"])
            if not budget_spent(exc, limit_exceeded, unexpected):
                yield _sse("usage", state["usage"])
                raise
            spent = True
            state["text_len"] += len(BUDGET_SPENT_REPLY)
            yield _sse("chunk", {"text": BUDGET_SPENT_REPLY})
            yield _sse("status", {"phase": "spent", "detail": BUDGET_SPENT_REPLY,
                                  "elapsed": round(time.time() - start, 1)})
        _log_turn(state, start, spent)

        if not state["text_len"]:
            yield _sse("status", {
                "phase": "truncated",
                "detail": "The assistant produced no output this turn.",
                "elapsed": round(time.time() - start, 1)})
        yield _sse("usage", state["usage"])

    async def _events(self, agent, message: str, state: dict, start: float,
                      pending_nav: list | None,
                      traced: list | None) -> AsyncIterator[str]:
        """The run's events in our SSE vocabulary, within the turn's request
        limit."""
        limits_cls = _limits_api()[0]
        kwargs = ({"usage_limits": limits_cls(request_limit=state["request_limit"])}
                  if limits_cls else {})
        async with agent.run_stream_events(message, **kwargs) as events:
            async for ev in events:
                # Ahead of the event: a reply sent back is known about before
                # the first words of the next, which must not count as its end.
                for out in drain_whole_events(traced):
                    yield out
                for out in self._translate(ev, state, start):
                    yield out
                # Traces before navigations: the panel draws the tool
                # bubble, then is asked to move.
                for out in drain_traces(traced):
                    yield out
                # After the tool result, so the panel has already drawn the
                # trace bubble by the time it is asked to move.
                for out in drain_navigations(pending_nav):
                    yield out

    def _translate(self, ev, state: dict, start: float) -> list[str]:
        """SSE events for one PydanticAI event. Empty for the ones the panel
        has no vocabulary for, which is most of them."""
        kind = getattr(ev, "event_kind", "")

        if kind == "function_tool_call":
            state["tool_calls"] += 1
            return [*self._flushed(state, start), *self._usage_so_far(state),
                    self._tool_status(ev, state["name_cache"], start,
                                      state.get("doc"))]

        if kind == "agent_run_result":
            state["usage"] = self._usage_of(ev) or state["usage"]
            return self._flushed(state, start)

        # `part_start` carries the FIRST piece of a text part; the deltas
        # that follow carry the rest. Handling only the deltas dropped the
        # opening of every single answer — "I cannot provide…" reached the
        # panel as " cannot provide…", and nobody noticed for as long as the
        # missing piece was a plausible word. It took a scripted model, whose
        # exact sentence is known in advance, to make a missing prefix
        # visible: the answer began "urement contract(s)…" and the test
        # could say what it should have been.
        if kind not in ("part_delta", "part_start"):
            return []

        text = (self._start_text(ev) if kind == "part_start"
                else self._delta_text(ev))
        if not text:
            return []
        if self._is_thinking(ev, kind):
            # Reasoning, not the answer. A ThinkingPart carries the SAME
            # fields as a TextPart -- `content`, `content_delta` -- so the
            # extraction above reads both alike, and until this branch
            # every word of a reasoning model's working-out went out as an
            # answer `chunk`. In production that stored 118k characters of
            # "The user wants me to..." as one assistant message, ran it
            # straight into the reply ("OK let me tell the user.All three
            # cards live."), and replayed the whole of it as history on the
            # next turn. Its own event keeps it out of all three.
            #
            # Not counted in text_len: a turn that only reasoned produced no
            # answer, and the truncated status below is right to say so.
            return [_sse("thinking", {"text": text})]
        gate = state.setdefault("gate", MarkupGate())
        held = gate.next_part() if kind == "part_start" else ""
        return self._reader_text(held + gate.feed(text), state, start)

    @staticmethod
    def _usage_so_far(state: dict) -> list[str]:
        """A usage event with the run's usage so far, when it has grown.

        Sent as each model request that called tools ends, so the turn is
        charged step by step (service._Meter): a turn that never reaches its
        end, stopped or cut off, has still paid for the requests it made.
        pydantic-ai updates the usage object in place, so the one the stage
        notices kept is current here."""
        live = (state.get("live_usage") or {}).get("usage")
        if live is None:
            return []
        counts = _usage_counts(live)
        if counts == state.get("usage_sent"):
            return []
        state["usage_sent"] = counts
        return [_sse("usage", counts)]

    def _flushed(self, state: dict, start: float) -> list[str]:
        """What the gate was still holding: the part it was reading is over."""
        return self._reader_text(state.setdefault("gate", MarkupGate()).flush(), state, start)

    @staticmethod
    def _reader_text(text: str, state: dict, start: float) -> list[str]:
        """SSE events for text that reached the reader; none for no text."""
        if not text:
            return []
        state["text_len"] += len(text)
        out = [_sse("chunk", {"text": text})]
        if not state["streaming"]:
            state["streaming"] = True
            out.insert(0, _sse("status", {
                "phase": "streaming", "detail": "Writing response...",
                "elapsed": round(time.time() - start, 1)}))
        return out

    @staticmethod
    def _is_thinking(ev, kind: str) -> bool:
        """Whether this part (or delta) is reasoning rather than answer.

        Read from pydantic-ai's own discriminator -- `part_kind` on a part,
        `part_delta_kind` on a delta, "thinking" for both -- rather than by
        importing the classes, because this module imports pydantic-ai
        lazily and a missing install must stay a clean
        PydanticAIUnavailable, not an ImportError at load.
        """
        obj = getattr(ev, "part" if kind == "part_start" else "delta", None)
        marker = (getattr(obj, "part_kind", None)
                  or getattr(obj, "part_delta_kind", None))
        return marker == "thinking"

    @staticmethod
    def _delta_text(ev) -> str:
        """Prose from a delta, empty for the tool-argument deltas that share
        the same event kind."""
        return getattr(getattr(ev, "delta", None), "content_delta", None) or ""

    @staticmethod
    def _start_text(ev) -> str:
        """Prose a part opened with, empty for tool-call parts.

        Reads `part.content` only when it is a string: a tool-call part
        carries structured arguments there, and streaming those to the panel
        as prose would print JSON into the conversation.
        """
        content = getattr(getattr(ev, "part", None), "content", None)
        return content if isinstance(content, str) else ""

    @staticmethod
    def _tool_status(ev, name_cache: dict, start: float, doc=None) -> str:
        """A tool_use status, with the proposal the Apply card renders from."""
        part = getattr(ev, "part", None)
        name = getattr(part, "tool_name", "") or ""
        raw = getattr(part, "args", None)
        try:
            args = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except json.JSONDecodeError:
            args = {}
        if not isinstance(args, dict):
            args = {}
        return _sse("status", tool_runtime.tool_use_status(
            name, args, name_cache, start, doc))

    @staticmethod
    def _usage_of(ev) -> dict | None:
        """Token counts, if this build of pydantic-ai exposes them."""
        result = getattr(ev, "result", None)
        usage = getattr(result, "usage", None)
        if callable(usage):
            try:
                usage = usage()
            except (TypeError, ValueError):
                return None
        return None if usage is None else _usage_counts(usage)
