"""The hub's view of Postgres: one LISTEN connection and a small read pool.

asyncpg directly rather than the SQLAlchemy engine: LISTEN needs a
connection held for the life of the process, which is exactly what a pooled
session must not do.
"""
from __future__ import annotations

import asyncio
import logging

import asyncpg

from src.domain.live import LiveEvent
from src.infra.postgres.pg_live_repo import CHANNEL

logger = logging.getLogger(__name__)

#: How long the change log is kept. A browser away longer reloads instead.
LOG_DAYS = 14
#: How long a read notification is kept. Unread ones stay until read.
READ_NOTIFICATION_DAYS = 120

_COLUMNS = ("seq, topic_type, topic_id, entity_type, entity_id, action, part, "
            "actor_id::text AS actor_id, actor_kind, client_id, audience, created_at")


def asyncpg_dsn(database_url: str) -> str:
    """The SQLAlchemy URL (postgresql+asyncpg://…) as asyncpg wants it."""
    return database_url.replace("postgresql+asyncpg://", "postgresql://", 1)


def _event(row) -> LiveEvent:
    return LiveEvent(
        seq=row["seq"], topic_type=row["topic_type"], topic_id=row["topic_id"],
        entity_type=row["entity_type"], entity_id=row["entity_id"],
        action=row["action"], part=row["part"], actor_id=row["actor_id"],
        actor_kind=row["actor_kind"], client_id=row["client_id"],
        audience=list(row["audience"] or []), created_at=row["created_at"],
    )


class PgLiveSource:
    def __init__(self, database_url: str) -> None:
        self._dsn = asyncpg_dsn(database_url)
        self._pool: asyncpg.Pool | None = None
        self._listener: asyncpg.Connection | None = None
        self._wake: asyncio.Event | None = None

    async def start(self) -> None:
        self._wake = asyncio.Event()
        if self._pool is None:
            self._pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=2)
        await self._listen()

    async def _listen(self) -> None:
        try:
            conn = await asyncpg.connect(self._dsn)
            await conn.add_listener(CHANNEL, self._ring)
            conn.add_termination_listener(self._lost)
            self._listener = conn
        except Exception:  # pylint: disable=broad-except
            # The poll in wait() keeps the hub going until the next attempt.
            logger.warning("live: LISTEN failed; polling until it reconnects", exc_info=True)
            self._listener = None

    def _ring(self, *_args) -> None:
        if self._wake is not None:
            self._wake.set()

    def _lost(self, *_args) -> None:
        self._listener = None

    async def wait(self, timeout: float) -> None:
        if self._listener is None or self._listener.is_closed():
            await self._listen()
        assert self._wake is not None
        try:
            await asyncio.wait_for(self._wake.wait(), timeout)
        except asyncio.TimeoutError:
            pass
        self._wake.clear()

    async def since(self, seq: int, limit: int) -> list[LiveEvent]:
        assert self._pool is not None
        rows = await self._pool.fetch(
            f"SELECT {_COLUMNS} FROM live_events WHERE seq > $1 ORDER BY seq LIMIT $2",
            seq, limit)
        return [_event(r) for r in rows]

    async def bounds(self) -> tuple[int, int]:
        assert self._pool is not None
        row = await self._pool.fetchrow("SELECT min(seq) AS lo, max(seq) AS hi FROM live_events")
        if row is None or row["lo"] is None:
            return (0, 0)
        return (row["lo"] - 1, row["hi"])

    async def housekeeping(self) -> None:
        # Every API process does this hourly; the deletes are idempotent.
        assert self._pool is not None
        await self._pool.execute(
            f"DELETE FROM live_events WHERE created_at < now() - interval '{LOG_DAYS} days'")
        await self._pool.execute(
            "DELETE FROM notifications WHERE read_at IS NOT NULL "
            f"AND created_at < now() - interval '{READ_NOTIFICATION_DAYS} days'")

    async def close(self) -> None:
        if self._listener is not None and not self._listener.is_closed():
            await self._listener.close()
        self._listener = None
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
