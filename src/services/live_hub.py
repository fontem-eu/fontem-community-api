"""One per API process: hears of every change and hands it to the streams it concerns.

Each API process holds one LISTEN connection (not one per browser) and reads
the change log from its own cursor whenever it is woken — by a notification,
or by a poll every few seconds in case one was missed while reconnecting.
Each event goes to the open streams of the users in its audience.

A browser's stream (src/api/routers/live.py) subscribes here. A slow browser
does not hold up the others: each stream has its own bounded queue, and one
that overflows is told to reload what it shows instead.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Protocol

from src.domain.live import LiveEvent

logger = logging.getLogger(__name__)

#: Events read per query while catching up.
FETCH = 500
#: The most a reconnecting browser is replayed. Further behind than that it
#: is quicker to reload than to apply each change in turn.
REPLAY_MAX = 500
#: Events a stream may have waiting before it is told to reload instead.
QUEUE_MAX = 1000


class LiveSource(Protocol):
    """Where the hub reads changes from, and how it is woken."""

    async def start(self) -> None: ...

    async def wait(self, timeout: float) -> None:
        """Return when there may be something new, or after ``timeout``."""

    async def since(self, seq: int, limit: int) -> list[LiveEvent]: ...

    async def bounds(self) -> tuple[int, int]: ...

    async def housekeeping(self) -> None: ...

    async def close(self) -> None: ...


class Subscription:
    """One open stream."""

    def __init__(self, user_id: str) -> None:
        self.user_id = user_id
        self.queue: asyncio.Queue[LiveEvent] = asyncio.Queue(maxsize=QUEUE_MAX)
        self.overflowed = False


# Its own state, the loop it runs in, and two timings: splitting them out
# would only move them.
class LiveHub:  # pylint: disable=too-many-instance-attributes
    def __init__(self, source: LiveSource, *, poll_s: float = 5.0,
                 housekeeping_s: float = 3600.0) -> None:
        self._source = source
        self._poll_s = poll_s
        self._housekeeping_s = housekeeping_s
        self._subs: set[Subscription] = set()
        self._cursor = 0
        self._task: asyncio.Task | None = None
        self._lock: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def cursor(self) -> int:
        """The newest change this process has handed out."""
        return self._cursor

    async def _ensure_running(self) -> None:
        # Started by the first stream, not at import or app start: the
        # moderation worker and every unit test build this module's
        # container without ever wanting a LISTEN connection.
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            # First use — or a new event loop, which only tests make (the
            # TestClient runs each request on its own): the old one's task
            # and lock died with it.
            self._loop, self._lock, self._task = loop, asyncio.Lock(), None
        assert self._lock is not None
        async with self._lock:
            if self._task is not None and not self._task.done():
                return
            await self._source.start()
            self._cursor = (await self._source.bounds())[1]
            self._task = asyncio.create_task(self._run(), name="live-hub")

    async def subscribe(self, user_id: str) -> Subscription:
        await self._ensure_running()
        sub = Subscription(user_id)
        self._subs.add(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        self._subs.discard(sub)

    @property
    def streams(self) -> int:
        return len(self._subs)

    async def replay(self, user_id: str, after: int) -> list[LiveEvent] | None:
        """What ``user_id`` missed since ``after``, or None when that cannot be
        told completely — the log was pruned past it, too much happened, or
        the cursor is from a database this one is not."""
        oldest, newest = await self._source.bounds()
        if after < oldest or after > max(newest, self._cursor):
            return None
        events = await self._source.since(after, REPLAY_MAX + 1)
        if len(events) > REPLAY_MAX:
            return None
        return [e for e in events if user_id in e.audience]

    async def _run(self) -> None:
        last_housekeeping = time.monotonic()
        while True:
            try:
                await self._source.wait(self._poll_s)
                await self._drain()
                if time.monotonic() - last_housekeeping >= self._housekeeping_s:
                    last_housekeeping = time.monotonic()
                    await self._source.housekeeping()
            except Exception:  # pylint: disable=broad-except
                # CancelledError is not an Exception: close() still stops this.
                logger.warning("live hub: read failed; retrying", exc_info=True)
                await asyncio.sleep(1)

    async def _drain(self) -> None:
        while True:
            events = await self._source.since(self._cursor, FETCH)
            for event in events:
                self._cursor = max(self._cursor, event.seq or 0)
                self._dispatch(event)
            if len(events) < FETCH:
                return

    def _dispatch(self, event: LiveEvent) -> None:
        audience = set(event.audience)
        # Nothing here awaits, so the set cannot change under the loop.
        for sub in self._subs:
            if sub.user_id not in audience:
                continue
            try:
                sub.queue.put_nowait(event)
            except asyncio.QueueFull:
                sub.overflowed = True

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # pylint: disable=broad-except
                pass
            self._task = None
            await self._source.close()
