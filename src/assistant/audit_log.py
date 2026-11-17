"""Every exchange with the assistant, kept for the administrators.

The platform answers for what its assistant says, so each chat turn (signed in or
not), each question put to Ask Dargle and each new version of an answer leaves a
record: who asked (an account, or a visitor), what they asked, what the assistant
said, the tools it ran and what the turn cost. The privacy policy says so, and
says how long: AI_AUDIT_KEPT_DAYS, 365 by default.

Recorded from the stream itself. Both the chat and the ask service already
describe a turn in SSE events — the text as `chunk`s, each tool as a
`tool_result`, the tokens as `usage`, a failure as `error`, and for an answer its
route, refusal and kept text as `ask_*` events — so an observer of the lines sees
everything a record needs, and neither service's internals had to change for it.

The record is apart from the conversation and answer tables on purpose. Their
owners can delete those; this stays for its retention period, because a record
its subject can erase is no record of what was said.

Written once the turn is over, on a session of its own. A turn that ends normally
is written before the stream closes. A turn the reader walks away from is
cancelled mid-stream, and every await in a cancelled request is cancelled again,
so that record is written by a task of its own. A failure to write is logged,
never raised: a broken record must not break the answer it records.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import AsyncIterator, Protocol

from src.assistant import spending
from src.assistant.tokens import TokenUsage, parse_sse_usage

logger = logging.getLogger(__name__)

SURFACES = ("chat", "ask", "ask_revision")
STATUSES = ("ok", "empty", "error", "cancelled", "routed", "refused")

KEPT_DAYS_ENV = "AI_AUDIT_KEPT_DAYS"
DEFAULT_KEPT_DAYS = 365

#: A tool's arguments as kept: enough to read what was looked up.
TOOL_ARGS_CHARS = 500
ERROR_CHARS = 2_000
#: A runaway turn is still one record, not an unbounded one.
MAX_TOOLS = 200
MAX_REPLY_CHARS = 200_000

#: How often one process deletes what has outlived its retention.
PURGE_EVERY = timedelta(hours=1)

#: Records being written after their turn was cancelled. Held so the event loop
#: does not drop a task nothing else refers to before it has run.
_PENDING: set[asyncio.Task] = set()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def kept_days() -> int:
    """The retention period. An unreadable or non-positive value falls back to
    the default: a typo in a values file must neither keep records forever nor
    delete them all."""
    raw = os.environ.get(KEPT_DAYS_ENV)
    try:
        days = int(raw) if raw else DEFAULT_KEPT_DAYS
    except ValueError:
        logger.error("%s is not a whole number; keeping %s days", KEPT_DAYS_ENV, DEFAULT_KEPT_DAYS)
        return DEFAULT_KEPT_DAYS
    return days if days > 0 else DEFAULT_KEPT_DAYS


def _parse(line: str) -> tuple[str, str] | None:
    """(event, raw data) from one SSE block, or None."""
    event = data = None
    for part in line.split("\n"):
        part = part.strip()
        if part.startswith("event:"):
            event = part[len("event:"):].strip()
        elif part.startswith("data:"):
            data = part[len("data:"):].strip()
    if event is None or data is None:
        return None
    return event, data


def _json(data: str) -> dict:
    try:
        obj = json.loads(data)
    except (ValueError, TypeError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _capped_args(args: object) -> str:
    text = json.dumps(args if isinstance(args, dict) else {}, default=str, ensure_ascii=False)
    return text if len(text) <= TOOL_ARGS_CHARS else text[:TOOL_ARGS_CHARS] + "…"


class AuditStore(Protocol):
    """Where records go: Postgres in production (src/infra/postgres/
    pg_ai_audit_repo.py), a list in the tests."""

    async def add(self, row: dict) -> None:  # pragma: no cover - protocol
        ...

    async def purge_before(self, cutoff: datetime) -> int:  # pragma: no cover - protocol
        ...


# One field per fact the record keeps; the stream fills most of them in.
@dataclass
class Interaction:  # pylint: disable=too-many-instance-attributes
    """One turn being recorded: what is known when it starts, and what the
    stream adds as it runs."""
    surface: str
    user_id: str | None
    question: str
    model: str | None = None
    locale: str | None = None
    conversation_key: str | None = None
    answer_id: str | None = None
    ask_id: str | None = None
    details: dict = field(default_factory=dict)
    #: Whether the turn ran on the asker's own key: then it costs us nothing.
    own_key: bool = False
    started_at: datetime = field(default_factory=_now)
    status: str | None = None
    error: str = ""
    usage: TokenUsage | None = None
    tools: list[dict] = field(default_factory=list)
    _t0: float = field(default_factory=time.monotonic)
    _chunks: list[str] = field(default_factory=list)
    _chars: int = 0
    #: For an answer, the text the ask service kept, which is what the page shows.
    _kept: str = ""

    def observe(self, line: str) -> None:
        """Take in one line of the turn's stream."""
        parsed = _parse(line)
        if parsed is None:
            return
        event, raw = parsed
        if event == "usage":
            self.usage = parse_sse_usage(event, raw) or self.usage
            return
        handler = _HANDLERS.get(event)
        if handler is not None:
            handler(self, _json(raw))

    def _chunk(self, data: dict) -> None:
        text = data.get("text")
        if not isinstance(text, str):
            delta = data.get("delta")
            text = delta.get("text") if isinstance(delta, dict) else None
        if isinstance(text, str) and text and self._chars < MAX_REPLY_CHARS:
            self._chunks.append(text)
            self._chars += len(text)

    def _tool(self, data: dict) -> None:
        if len(self.tools) >= MAX_TOOLS or not data.get("tool"):
            return
        self.tools.append({
            "tool": str(data.get("tool")),
            "args": _capped_args(data.get("args")),
            "elapsed": data.get("elapsed"),
            "bytes": data.get("bytes"),
            "truncated": bool(data.get("truncated")),
            "call_id": data.get("call_id") or "",
        })

    def _error(self, data: dict) -> None:
        message = data.get("error") or data.get("message") or data.get("detail") or "error"
        self.error = str(message)[:ERROR_CHARS]

    def _meta(self, data: dict) -> None:
        if data.get("model") and not self.model:
            self.model = str(data["model"])

    def _route(self, data: dict) -> None:
        self.ask_id = data.get("ask_id") or self.ask_id
        self.details.update({"route": data.get("route"), "route_layer": data.get("layer"),
                             "route_confidence": data.get("confidence")})

    def _refused(self, data: dict) -> None:
        self.status = "refused"
        self.details["check"] = {"message": data.get("message") or "",
                                 "categories": data.get("categories") or [],
                                 "reason": data.get("reason") or ""}

    def _started(self, data: dict) -> None:
        self.answer_id = data.get("answer_id") or self.answer_id
        self._meta(data)

    def _answer(self, data: dict) -> None:
        self.answer_id = data.get("answer_id") or self.answer_id

    def _done(self, data: dict) -> None:
        self.answer_id = data.get("answer_id") or self.answer_id
        if data.get("refused"):
            self.status = "refused"
        elif not data.get("answered") and self.answer_id is None and self.status is None:
            # Sent to the search results: the router decided, no model ran.
            self.status = "routed"
        body = data.get("body")
        if isinstance(body, str) and body.strip():
            self._kept = body

    def _outcome(self, reply: str, cancelled: bool, failure: BaseException | None) -> str:
        """How the turn ended, when the stream did not already say (routed, refused)."""
        if self.status is not None:
            return self.status
        if failure is not None:
            self.error = self.error or f"{type(failure).__name__}: {failure}"[:ERROR_CHARS]
            return "error"
        if cancelled:
            return "cancelled"
        if self.error:
            return "error"
        return "ok" if reply.strip() else "empty"

    def _cost(self) -> int:
        """What the turn cost us: nothing on the asker's own key or a local model."""
        billed = spending.billed_model(self.own_key, self.model) if self.model else None
        if billed is None or self.usage is None:
            return 0
        return spending.cost_micro_eur(billed, self.usage)

    def close(self, *, cancelled: bool = False, failure: BaseException | None = None) -> dict:
        """The record, as a row."""
        reply = self._kept or "".join(self._chunks)
        status = self._outcome(reply, cancelled, failure)
        usage = self.usage
        return {
            "created_at": self.started_at,
            "finished_at": _now(),
            "surface": self.surface,
            "asker": "user" if self.user_id else "visitor",
            "user_id": self.user_id,
            "question": self.question,
            "details": self.details,
            "reply": reply,
            "tools": self.tools,
            "model": self.model,
            "locale": self.locale,
            "tokens_in": usage.input_tokens if usage else None,
            "tokens_out": usage.output_tokens if usage else None,
            "tokens_cached": usage.cached_tokens if usage else None,
            "cost_micro_eur": self._cost(),
            "duration_ms": int((time.monotonic() - self._t0) * 1000),
            "status": status,
            "error": self.error,
            "conversation_key": self.conversation_key,
            "answer_id": self.answer_id,
            "ask_id": self.ask_id,
        }


_HANDLERS = {
    "chunk": Interaction._chunk,  # pylint: disable=protected-access
    "tool_result": Interaction._tool,  # pylint: disable=protected-access
    "error": Interaction._error,  # pylint: disable=protected-access
    "meta": Interaction._meta,  # pylint: disable=protected-access
    "ask_route": Interaction._route,  # pylint: disable=protected-access
    "ask_refused": Interaction._refused,  # pylint: disable=protected-access
    "ask_started": Interaction._started,  # pylint: disable=protected-access
    "ask_answer": Interaction._answer,  # pylint: disable=protected-access
    "ask_done": Interaction._done,  # pylint: disable=protected-access
}


class AuditLog:
    """Keeps the records. One per process (APP scope)."""

    def __init__(self, store: AuditStore, days: int | None = None) -> None:
        self._store = store
        self._days = days or kept_days()
        self._last_purge: datetime | None = None

    @property
    def days(self) -> int:
        return self._days

    async def recorded(self, interaction: Interaction,
                       stream: AsyncIterator[str]) -> AsyncIterator[str]:
        """The stream, unchanged, with its record kept when it ends."""
        cancelled = True
        failure: BaseException | None = None
        try:
            async for line in stream:
                try:
                    interaction.observe(line)
                except Exception:  # pylint: disable=broad-exception-caught
                    # A record missing a detail beats an answer cut off by it.
                    logger.exception("ai audit: could not read a line of a %s turn",
                                     interaction.surface)
                yield line
            cancelled = False
        except Exception as exc:
            failure, cancelled = exc, False
            raise
        finally:
            row = interaction.close(cancelled=cancelled, failure=failure)
            if cancelled:
                self._keep_later(row)
            else:
                await self.keep(row)

    def _keep_later(self, row: dict) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - a stream always runs in a loop
            logger.error("ai audit: no event loop to keep a cancelled %s turn", row["surface"])
            return
        task = loop.create_task(self.keep(row))
        _PENDING.add(task)
        task.add_done_callback(_PENDING.discard)

    async def keep(self, row: dict) -> None:
        """Write one record, and now and then delete the expired ones."""
        try:
            await self._store.add(row)
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("ai audit: could not keep the record of a %s turn by %s",
                             row.get("surface"), row.get("asker"))
            return
        now = _now()
        if self._last_purge is None or now - self._last_purge >= PURGE_EVERY:
            self._last_purge = now
            try:
                gone = await self._store.purge_before(now - timedelta(days=self._days))
            except Exception:  # pylint: disable=broad-exception-caught
                logger.exception("ai audit: could not delete expired records")
                return
            if gone:
                logger.info("ai audit: deleted %d records older than %d days", gone, self._days)


async def settle() -> None:
    """Wait for records still being written (tests, and a clean shutdown)."""
    while _PENDING:
        await asyncio.gather(*list(_PENDING), return_exceptions=True)
