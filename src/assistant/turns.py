"""Assistant turns that outlive the request that started them.

A signed-in turn used to run inside its HTTP response: the turn was the
response's generator, so when the connection went, Starlette cancelled it.
On a phone that is any switch to another app. The turn stopped mid-step, and
since its rows were committed at the end, nothing of it was kept, not even the
question; nor was its cost counted against the user's cap, although the
provider had billed it (2026-11-20, reported by the owner).

Nothing about the turn needed the browser. Its tools run here, as the user,
and the browser only draws what they did. So a turn now runs as a task of its
own, `TurnRunner`, and what it streams goes to a `TurnStore` as numbered
events. The request that started it follows those events, and so can any
later request: the panel reconnects with the last number it saw and reads on.
A turn that finished while nobody was watching is read back the same way.

What changes because the work outlives the request:

* A turn can be stopped (`stop`), since closing the tab no longer does it.
* It has a wall-clock limit, `Timing.max_seconds`.
* One turn per conversation runs at a time; the store refuses a second.
* A pod that dies takes its turns with it. Each running turn beats a heartbeat
  into the store; a follower that finds one older than `Timing.stale_seconds`
  closes the turn as interrupted, so the panel says so instead of waiting
  forever. A pod shutting down closes its own turns the same way.

Signed-out visitors are not on this path: nothing of theirs is kept, so there
is nothing to come back to, and their turns still run inside the request.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
import weakref
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, AsyncContextManager, ClassVar

from src.assistant.tool_runtime import _sse

if TYPE_CHECKING:  # pragma: no cover
    from src.assistant.service import AssistantService, ChatRequest

logger = logging.getLogger(__name__)

RUNNING = "running"
DONE = "done"
STOPPED = "stopped"
INTERRUPTED = "interrupted"

#: Events a follower reads per query.
PAGE = 500

#: A comment line: SSE clients ignore it, and it keeps a quiet stream (a long
#: tool call) from looking idle to the proxies in between.
KEEPALIVE = ": keepalive\n\n"

#: What the panel shows when a turn ends without its answer.
TOO_LONG = "The assistant took too long and was stopped. Ask again, perhaps in smaller steps."
RESTARTED = "The assistant was interrupted by a server restart. Ask again."
LOST = "The assistant stopped answering, probably because a server restarted. Ask again."
FAILED = "The assistant hit an internal error. The turn was cut short; please try again."


@dataclass(frozen=True)
class Timing:
    """How often things happen. Production uses the defaults; tests shrink them."""

    #: How often what the turn streamed is written to the store.
    flush_seconds: float = 0.25
    #: How often a turn with nothing to write still says it is alive, and reads
    #: whether another pod was asked to stop it.
    heartbeat_seconds: float = 5.0
    #: A running turn whose heartbeat is older than this has lost its pod.
    stale_seconds: float = 60.0
    #: How often a follower looks for new events.
    poll_seconds: float = 0.4
    keepalive_seconds: float = 15.0
    #: The longest a turn may run. A turn has a budget of model requests, but a
    #: slow tool or provider can still hold it far longer than anyone waits.
    max_seconds: float = 900.0
    #: How long a finished turn's events are kept for a panel to read back.
    keep_hours: float = 24.0


@dataclass(frozen=True)
class TurnRecord:
    id: str
    user_id: str
    conversation_key: str
    status: str
    last_seq: int
    stop_requested: bool
    heartbeat_at: datetime

    @property
    def running(self) -> bool:
        return self.status == RUNNING


class TurnInProgress(Exception):
    """The conversation already has a turn running."""

    def __init__(self, turn_id: str) -> None:
        super().__init__(f"turn {turn_id} is still running")
        self.turn_id = turn_id


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _with_id(line: str, seq: int) -> str:
    """The event with its number as an SSE `id:` field, after its data so a
    reader that looks for `event:` at the start of a block still finds it."""
    return line.rstrip("\n") + f"\nid: {seq}\n\n"


class TurnStore(ABC):
    """Where turns and what they streamed are kept."""

    @abstractmethod
    async def begin(self, user_id: str, conversation_key: str, *,
                    stale_before: datetime, purge_before: datetime) -> TurnRecord:
        """A new running turn. Raises `TurnInProgress` when the conversation has
        a live one; one whose heartbeat is older than `stale_before` is closed
        as interrupted first. Turns that ended before `purge_before` go."""

    @abstractmethod
    async def append(self, turn_id: str, lines: list[str]) -> bool:
        """Write `lines` as the turn's next events and beat its heartbeat.
        True when the turn should stop: it was asked to, or it is not running."""

    @abstractmethod
    async def finish(self, turn_id: str, status: str, lines: list[str]) -> None:
        """Write the last events and close the turn, if it is still running."""

    @abstractmethod
    async def events_after(self, turn_id: str, after: int,
                           limit: int = PAGE) -> list[tuple[int, str]]:
        """(seq, line) for the turn's events numbered above `after`, in order."""

    @abstractmethod
    async def get(self, turn_id: str) -> TurnRecord | None: ...

    @abstractmethod
    async def running_turn(self, user_id: str, conversation_key: str) -> TurnRecord | None: ...

    @abstractmethod
    async def request_stop(self, turn_id: str) -> None: ...

    @abstractmethod
    async def give_up(self, turn_id: str, stale_before: datetime, lines: list[str]) -> bool:
        """Close a running turn whose heartbeat is older than `stale_before` as
        interrupted, with `lines` as its last events. False if it is not one."""


class InMemoryTurnStore(TurnStore):
    """The store for tests. Plain dicts: no asyncio objects, so it works from
    whichever event loop calls it."""

    def __init__(self) -> None:
        self.turns: dict[str, TurnRecord] = {}
        self.events: dict[str, list[str]] = {}
        self.finished_at: dict[str, datetime] = {}

    async def begin(self, user_id, conversation_key, *, stale_before, purge_before):
        expired = [old for old, at in self.finished_at.items() if at < purge_before]
        for old in expired:
            self.turns.pop(old, None)
            self.events.pop(old, None)
            self.finished_at.pop(old)
        live = await self.running_turn(user_id, conversation_key)
        if live is not None:
            if live.heartbeat_at >= stale_before:
                raise TurnInProgress(live.id)
            self._close(live.id, INTERRUPTED,
                        [_sse("error", {"error": LOST, "code": "turn_lost"}), _sse("done", {})])
        record = TurnRecord(str(uuid.uuid4()), user_id, conversation_key, RUNNING, 0,
                            False, _now())
        self.turns[record.id] = record
        self.events[record.id] = []
        return record

    async def append(self, turn_id, lines):
        record = self.turns.get(turn_id)
        if record is None or not record.running:
            return True
        self.events[turn_id].extend(lines)
        self.turns[turn_id] = replace(record, last_seq=len(self.events[turn_id]),
                                      heartbeat_at=_now())
        return record.stop_requested

    async def finish(self, turn_id, status, lines):
        record = self.turns.get(turn_id)
        if record is not None and record.running:
            self._close(turn_id, status, lines)

    def _close(self, turn_id: str, status: str, lines: list[str]) -> None:
        self.events[turn_id].extend(lines)
        self.turns[turn_id] = replace(self.turns[turn_id], status=status,
                                      last_seq=len(self.events[turn_id]))
        self.finished_at[turn_id] = _now()

    async def events_after(self, turn_id, after, limit=PAGE):
        lines = self.events.get(turn_id, [])
        return [(i + 1, line) for i, line in enumerate(lines)][after:after + limit]

    async def get(self, turn_id):
        return self.turns.get(turn_id)

    async def running_turn(self, user_id, conversation_key):
        return next((t for t in self.turns.values()
                     if t.running and t.user_id == user_id
                     and t.conversation_key == conversation_key), None)

    async def request_stop(self, turn_id):
        record = self.turns.get(turn_id)
        if record is not None:
            self.turns[turn_id] = replace(record, stop_requested=True)

    async def give_up(self, turn_id, stale_before, lines):
        record = self.turns.get(turn_id)
        if record is None or not record.running or record.heartbeat_at >= stale_before:
            return False
        self._close(turn_id, INTERRUPTED, lines)
        return True


#: Opens what a turn runs on: an AssistantService with a database session of
#: its own, for as long as the turn takes, which is longer than any request.
ServiceOpener = Callable[[], AsyncContextManager["AssistantService"]]


def scoped_service(container) -> ServiceOpener:
    """Each turn on a request scope of its own, opened from the app's dishka
    container: a database session and services that last as long as the turn,
    and close when it ends rather than when the request that started it does."""
    # pylint: disable-next=import-outside-toplevel
    from src.assistant.service import AssistantService

    @contextlib.asynccontextmanager
    async def open_service():
        async with container() as scope:
            yield await scope.get(AssistantService)

    return open_service


def _take(pending: list[str]) -> list[str]:
    batch = pending[:]
    pending.clear()
    return batch


class TurnRunner:
    """Runs signed-in turns as tasks of their own; see the module docstring."""

    #: Every runner in this process, for the app's shutdown (`shutdown_all`).
    _live: ClassVar[weakref.WeakSet] = weakref.WeakSet()

    def __init__(self, store: TurnStore, open_service: ServiceOpener,
                 timing: Timing | None = None) -> None:
        self._store = store
        self._open = open_service
        self._timing = timing or Timing()
        # Strong references: the event loop keeps only weak ones to tasks.
        self._tasks: dict[str, asyncio.Task] = {}
        self._stops: set[str] = set()
        TurnRunner._live.add(self)

    @property
    def store(self) -> TurnStore:
        return self._store

    async def start(self, req: ChatRequest) -> TurnRecord:
        """Begin a turn and return at once; it runs whether anyone follows it."""
        now = _now()
        record = await self._store.begin(
            req.user_id or "", req.conversation_key,
            stale_before=now - timedelta(seconds=self._timing.stale_seconds),
            purge_before=now - timedelta(hours=self._timing.keep_hours))
        task = asyncio.create_task(self._run(record.id, req), name=f"assist-turn-{record.id}")
        self._tasks[record.id] = task
        task.add_done_callback(lambda _t, turn_id=record.id: self._forget(turn_id))
        return record

    def _forget(self, turn_id: str) -> None:
        self._tasks.pop(turn_id, None)
        self._stops.discard(turn_id)

    async def stop(self, turn_id: str) -> None:
        """Ask a turn to stop. On this pod it stops at its next flush; on
        another, at its next heartbeat."""
        if turn_id in self._tasks:
            self._stops.add(turn_id)
        await self._store.request_stop(turn_id)

    async def _produce(self, req: ChatRequest, out: list[str]) -> None:
        async with self._open() as service:
            async for line in service.turn(req):
                out.append(line)

    async def _run(self, turn_id: str, req: ChatRequest) -> None:
        try:
            await self._supervise(turn_id, req)
        except Exception:  # pylint: disable=broad-exception-caught
            # A task's exception goes nowhere unless someone awaits it.
            logger.exception("assistant turn %s failed outside the turn itself", turn_id)

    async def _supervise(self, turn_id: str, req: ChatRequest) -> None:
        """Run the turn, writing what it streams, until it ends or is stopped."""
        pending: list[str] = []
        worker = asyncio.create_task(self._produce(req, pending))
        status, closing = DONE, []
        try:
            async with asyncio.timeout(self._timing.max_seconds):
                if await self._pump(turn_id, worker, pending):
                    status = STOPPED
                    closing.append(_sse("stopped", {"reason": "asked"}))
        except TimeoutError:
            status = STOPPED
            closing.append(_sse("stopped", {"reason": "time", "detail": TOO_LONG,
                                            "code": "turn_too_long"}))
        except asyncio.CancelledError:
            # This pod is shutting down.
            status = INTERRUPTED
            closing.append(_sse("error", {"error": RESTARTED, "code": "turn_restarted"}))
            raise
        finally:
            await self._settle(worker, closing)
            closing.append(_sse("done", {}))
            await self._store.finish(turn_id, status, _take(pending) + closing)

    async def _pump(self, turn_id: str, worker: asyncio.Task, pending: list[str]) -> bool:
        """Write what the turn streams until it ends. True when it was stopped."""
        last_write = time.monotonic()
        while not worker.done():
            await asyncio.wait({worker}, timeout=self._timing.flush_seconds)
            if worker.done():
                return False
            if turn_id in self._stops:
                return True
            quiet = time.monotonic() - last_write
            if not pending and quiet < self._timing.heartbeat_seconds:
                continue
            batch = _take(pending)
            try:
                stop = await self._store.append(turn_id, batch)
            except Exception:  # pylint: disable=broad-exception-caught
                # Kept for the next write rather than lost: a database blip
                # should cost a moment's delay, not the answer.
                logger.warning("assistant turn %s: could not write events", turn_id,
                               exc_info=True)
                pending[:0] = batch
                continue
            last_write = time.monotonic()
            if stop:
                return True
        return False

    @staticmethod
    async def _settle(worker: asyncio.Task, closing: list[str]) -> None:
        """Let the turn put away what it has, or say why it ended badly."""
        if not worker.done():
            worker.cancel()
            # The turn keeps its rows when cancelled (service._member_turn);
            # give it the moment that takes.
            await asyncio.wait({worker}, timeout=10)
            return
        if not worker.cancelled() and worker.exception() is not None:
            logger.error("assistant turn failed", exc_info=worker.exception())
            closing.insert(0, _sse("error", {"error": FAILED, "code": "turn_failed"}))

    async def follow(self, turn_id: str, after: int = 0, *,
                     announce: bool = False) -> AsyncIterator[str]:
        """The turn's events numbered above `after`, then each new one as it is
        written, until the turn has ended and everything it wrote was sent.

        Leaving early (a closed connection) does nothing to the turn.
        """
        if announce:
            yield _sse("turn", {"turn_id": turn_id})
        quiet_since = time.monotonic()
        ended = False
        while True:
            events = await self._store.events_after(turn_id, after)
            for seq, line in events:
                after = seq
                yield _with_id(line, seq)
            if events:
                quiet_since = time.monotonic()
                continue
            if ended:
                return
            running = await self._still_running(turn_id)
            if running is None:
                return
            if not running:
                # Its last events were written with its status, in one
                # transaction: one more read collects any written meanwhile.
                ended = True
                continue
            if time.monotonic() - quiet_since >= self._timing.keepalive_seconds:
                quiet_since = time.monotonic()
                yield KEEPALIVE
            await asyncio.sleep(self._timing.poll_seconds)

    async def _still_running(self, turn_id: str) -> bool | None:
        """Whether the turn is running; None when there is no such turn.

        A turn whose heartbeat stopped has lost its pod, and is closed here as
        interrupted. If closing it fails, it beat again or another follower
        closed it first: it counts as running until the next look says which.
        """
        record = await self._store.get(turn_id)
        if record is None:
            return None
        if not record.running:
            return False
        stale_before = _now() - timedelta(seconds=self._timing.stale_seconds)
        if record.heartbeat_at >= stale_before:
            return True
        return not await self._store.give_up(
            turn_id, stale_before, [_sse("error", {"error": LOST, "code": "turn_lost"}), _sse("done", {})])

    async def shutdown(self, grace: float = 5.0) -> None:
        """Close this runner's turns as interrupted: the pod is going away."""
        owned = dict(self._tasks)
        for task in owned.values():
            task.cancel()
        if owned:
            await asyncio.wait(owned.values(), timeout=grace)
        # A task cancelled before it first ran never reaches its own clean-up,
        # and one may outlast the grace; `finish` leaves closed turns alone.
        for turn_id in owned:
            with contextlib.suppress(Exception):
                await self._store.finish(turn_id, INTERRUPTED, [
                    _sse("error", {"error": RESTARTED, "code": "turn_restarted"}), _sse("done", {})])

    @classmethod
    async def shutdown_all(cls) -> None:
        for runner in cls._live:
            with contextlib.suppress(Exception):
                await runner.shutdown()
