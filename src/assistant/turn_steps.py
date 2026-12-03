"""How many model requests a turn may make, and what it is told as they run out.

A turn is bounded by closing its tools: from some request on the model is
offered none and has to answer with what it has. Closing them is not enough on
its own. A model that is not told still wants the next look-up, and with no
tools declared the provider has nothing to turn that into, so the call comes
back as plain text and is taken for the answer. On 2026-11-03 every structured
answer on MiniMax ended that way: nine rounds of looking, then
`]<]minimax[>[<invoke name="mcp__gmr__query_graph">…` kept as the answer, with no
verdict and no chart, because those tools had closed with the others.

So each stage says what it allows, and a turn can keep the tools that finish
its work open for a few requests after the look-ups close.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from src.assistant.calc_tools import CALC_TOOL_NAME

#: Matches the other engines so a comparison measures the loop, not a
#: different budget. From this model request on, the turn's tools are
#: withdrawn and the model has to answer with what it has.
#:
#: It was declared and never applied: pydantic-ai's own default is 50
#: requests, and a 1.7B that repeats one call ran all 50 (~200 s) in the
#: gates, on every engine-selected environment including production. The
#: turn ended in an error the panel shows instead of an answer, or in an
#: answer about the error (ASSIST-21/22/25, 2026-10-26..29).
#:
#: 30 since 2026-12-03 (owner), up from 10. A broad question (a household's
#: finances against regional statistics) spent its nine rounds of look-ups
#: finding its way around the stats store and closed before reaching the
#: figures, twice in a row. What a turn costs is not the constraint while there are few
#: users. A model that loops is still stopped by REPEATS_TO_CLOSE.
MAX_ITERATIONS = 30

#: Byte-identical calls after which the tools close for the rest of the
#: turn. tool_runtime already answers the third such call with "answer
#: now" instead of running it, but a small model reads that and calls
#: again; withdrawing the tools is what makes it answer.
REPEATS_TO_CLOSE = 3

OPEN = "open"
CLOSING = "closing"
FINAL = "final"

#: What the model is told on the request that has no tools.
#:
#: Until 2026-12-03 it opened "No tools are available any more", and DeepSeek
#: passed that on as "I have no tools available this turn": the reader took
#: the assistant to be broken, when the turn had used up its look-ups. So it
#: names the reason, and what the reader can do about it.
NO_MORE_TOOLS = (
    "The look-ups for this message are over: no tool can be called again in "
    "this reply. Do not write a tool call: anything you write now reaches the "
    "reader exactly as written. Write your complete reply now from what you "
    "have already found. Where something is left unchecked, say that this "
    "message's look-ups ran out before you could check it and that the reader "
    "can ask you to carry on; do not say that you have no tools."
)

#: Requests a chat turn keeps the calculator for once its look-ups close.
#:
#: The prompt has every derived figure come from the calculator, and the
#: calculator closed with the look-ups. On 2026-12-03 a turn that ran out of
#: look-ups would not work out 4,000 - 2,500 for the reader, rightly, as its
#: instructions forbid arithmetic done in its head. Two: one for the figures,
#: and one for a figure that needs the first.
CALCULATOR_STEPS = 2

#: What a chat turn is told on the requests that keep only the calculator.
CALCULATOR_ONLY = (
    "The look-ups for this message are over; only the calculator is left, for "
    "a step or two. Use it now for any figure your reply needs (a total, a "
    "difference, a share, a projection), then write your complete reply from "
    "what you have already found."
)


#: What the model is told once it has put a decision to the user: a card to
#: apply or reject, a query diff, a page to open. Since 2026-11-20 the turn
#: ends there. Before, the model kept going, and the cards the user had to
#: act on scrolled away under the rest of its output.
HAND_OVER = (
    "You have asked the user to decide something: it is in front of them as a "
    "card to apply or reject, or a page to open. Stop here and hand over. In "
    "one or two short sentences, say what you are asking them to decide and "
    "what you will do next. Do not write a tool call. Their decision comes "
    "back to you as their next message, and you continue from it."
)


def _result_of(part):
    """A tool return's content as a dict, or None."""
    content = getattr(part, "content", None)
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return None
    return content if isinstance(content, dict) else None


def awaiting_user(messages) -> bool:
    """Whether a tool in this turn has put a decision to the user.

    A proposal (`"proposed": true`) is a card only they can apply; a
    navigation is a page they are asked to open. An edit the server saved
    itself, or a refused proposal, decides nothing and does not count.
    """
    for msg in messages or ():
        for part in getattr(msg, "parts", ()):
            if getattr(part, "part_kind", "") != "tool-return":
                continue
            result = _result_of(part)
            if result and (result.get("proposed") is True
                           or (result.get("ok") is True and "navigated_to" in result)):
                return True
    return False


def _call_key(part) -> str:
    """One tool call as a comparable string: name and canonical arguments."""
    args = part.args
    if isinstance(args, str):
        try:
            args = json.loads(args or "{}")
        except ValueError:
            pass
    return part.tool_name + json.dumps(args, sort_keys=True, default=str)


def repeated_call(messages, times: int) -> bool:
    """Whether any byte-identical tool call occurs `times` times in the
    turn's messages so far."""
    seen: dict[str, int] = {}
    for msg in messages or ():
        for part in getattr(msg, "parts", ()):
            if getattr(part, "part_kind", "") != "tool-call":
                continue
            key = _call_key(part)
            seen[key] = seen.get(key, 0) + 1
            if seen[key] >= times:
                return True
    return False


#: The `status` phase of a reply that was not finished and is being redone.
SENT_BACK = "sent_back"


@dataclass(frozen=True)
class StepBudget:  # pylint: disable=too-many-instance-attributes
    """One turn's requests: `lookups` with every tool (run_step counts from 1,
    so request `lookups` is the first without them), then `closing_steps` with
    only `closing_tools`, then one with none."""
    lookups: int = MAX_ITERATIONS
    closing_tools: frozenset[str] = frozenset()
    closing_steps: int = 0
    closing_directive: str = ""
    #: The tools a finished turn must have called, and what to tell a model
    #: that writes its reply without them. It is told once: a reply without
    #: them beats no reply.
    required_tools: frozenset[str] = frozenset()
    required_notice: str = ""
    #: What else makes a reply not finished: `(ctx, text) -> notice or None`. Each
    #: sends a reply back at most once, for the same reason.
    reply_checks: tuple = ()

    @property
    def request_limit(self) -> int:
        """The run's hard ceiling, two requests past the last with tools: room
        for the answer once they are gone. A model that still asks for a tool
        it is no longer offered gets a retry prompt from pydantic-ai, and this
        is what ends that."""
        return (self.lookups + self.closing_steps + 2
                + (1 if self.required_tools else 0) + len(self.reply_checks))

    @property
    def retries(self) -> int:
        """How many times pydantic-ai lets a model call a tool that is closed
        before ending the run. One would end it before the closing steps are
        used, so each of them gets one of its own."""
        return 1 + self.closing_steps

    def stage(self, ctx) -> str:
        if repeated_call(ctx.messages, REPEATS_TO_CLOSE) or awaiting_user(ctx.messages):
            return FINAL
        if ctx.run_step < self.lookups:
            return OPEN
        closes_at = self.lookups + self.closing_steps
        if ctx.run_step < closes_at:
            return CLOSING
        # Sent back on the last closing step, it still needs the tool it was told to call.
        return CLOSING if ctx.run_step == closes_at and self.still_required(ctx) else FINAL

    def prepare(self, ctx, tool_def):
        """pydantic-ai `prepare` hook shared by every tool of a turn. Plain,
        not async: pydantic-ai (>= 2.63, requirements.txt) awaits a prepare
        hook's result only when it is awaitable."""
        stage = self.stage(ctx)
        if stage == OPEN or (stage == CLOSING and tool_def.name in self.closing_tools):
            return tool_def
        return None

    def still_required(self, ctx) -> bool:
        """Whether the turn has not yet called every required tool."""
        if not self.required_tools:
            return False
        called = {getattr(part, "tool_name", "")
                  for message in ctx.messages or ()
                  for part in getattr(message, "parts", ())
                  if getattr(part, "part_kind", "") == "tool-call"}
        return not self.required_tools <= called

    def unfinished(self, ctx, text: str) -> list[tuple[object, str]]:
        """What a model has to be told about a reply it thinks is finished, each
        with what identifies the reason, since a notice can name what it found."""
        found = [("required", self.required_notice)] if self.still_required(ctx) else []
        for check in self.reply_checks:
            notice = check(ctx, text)
            if notice:
                found.append((check, notice))
        return found

    def directive(self, ctx) -> str | None:
        """What the model has to be told at this stage, if anything."""
        stage = self.stage(ctx)
        if stage == FINAL:
            return HAND_OVER if awaiting_user(ctx.messages) else NO_MORE_TOOLS
        return (self.closing_directive or None) if stage == CLOSING else None


#: A chat turn: every tool, then the calculator alone, then none. A structured
#: answer has its own (ask/harness.py), which keeps the calculator too.
DEFAULT_STEPS = StepBudget(closing_tools=frozenset({CALC_TOOL_NAME}),
                           closing_steps=CALCULATOR_STEPS,
                           closing_directive=CALCULATOR_ONLY)
