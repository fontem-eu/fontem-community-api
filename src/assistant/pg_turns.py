"""`TurnStore` on Postgres (migration 043). See src/assistant/turns.py.

Every call is a short transaction on a session of its own, never the turn's:
the turn's session belongs to the turn, and these calls come from its runner
and from whichever request is following it, on any pod.
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.assistant.turns import INTERRUPTED, LOST, PAGE, TurnInProgress, TurnRecord, TurnStore
from src.assistant.tool_runtime import _sse

_COLUMNS = ("CAST(id AS text) AS id, CAST(user_id AS text) AS user_id, conversation_key, "
            "status, last_seq, stop_requested, heartbeat_at")


def _record(row) -> TurnRecord:
    return TurnRecord(row.id, row.user_id, row.conversation_key, row.status, row.last_seq,
                      row.stop_requested, row.heartbeat_at)


async def _insert_events(session: AsyncSession, turn_id: str, first_seq: int,
                         lines: list[str]) -> None:
    if not lines:
        return
    await session.execute(
        text("INSERT INTO assist_turn_events (turn_id, seq, line) "
             "VALUES (CAST(:turn_id AS uuid), :seq, :line)"),
        [{"turn_id": turn_id, "seq": first_seq + i, "line": line}
         for i, line in enumerate(lines, start=1)])


async def _close(session: AsyncSession, turn_id: str, status: str, lines: list[str],
                 stale_before: datetime | None = None) -> bool:
    """Close a running turn with `lines` as its last events. With
    `stale_before`, only if its heartbeat is older than that."""
    stale = "" if stale_before is None else " AND heartbeat_at < :stale_before"
    row = (await session.execute(
        text("UPDATE assist_turns SET status = :status, finished_at = now(), "
             "last_seq = last_seq + :n "
             f"WHERE id = CAST(:id AS uuid) AND status = 'running'{stale} "
             "RETURNING last_seq"),
        {"status": status, "n": len(lines), "id": turn_id,
         **({} if stale_before is None else {"stale_before": stale_before})})).first()
    if row is None:
        return False
    await _insert_events(session, turn_id, row.last_seq - len(lines), lines)
    return True


class PgTurnStore(TurnStore):

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        self._factory = factory

    async def begin(self, user_id, conversation_key, *, stale_before, purge_before):
        async with self._factory() as session, session.begin():
            await session.execute(
                text("DELETE FROM assist_turns WHERE finished_at < :before"),
                {"before": purge_before})
            live = (await session.execute(
                text("SELECT CAST(id AS text) AS id, heartbeat_at FROM assist_turns "
                     "WHERE user_id = CAST(:user_id AS uuid) AND conversation_key = :key "
                     "AND status = 'running' FOR UPDATE"),
                {"user_id": user_id, "key": conversation_key})).first()
            if live is not None:
                if live.heartbeat_at >= stale_before:
                    raise TurnInProgress(live.id)
                # Its pod is gone; it would otherwise hold the conversation
                # until somebody happened to follow it.
                await _close(session, live.id, INTERRUPTED,
                             [_sse("error", {"error": LOST}), _sse("done", {})])
            try:
                async with session.begin_nested():
                    row = (await session.execute(
                        text("INSERT INTO assist_turns (id, user_id, conversation_key) "
                             "VALUES (CAST(:id AS uuid), CAST(:user_id AS uuid), :key) "
                             f"RETURNING {_COLUMNS}"),
                        {"id": str(uuid.uuid4()), "user_id": user_id,
                         "key": conversation_key})).one()
            except IntegrityError as exc:
                # Another request started one between our read and our write.
                raise TurnInProgress("") from exc
            return _record(row)

    async def append(self, turn_id, lines):
        async with self._factory() as session, session.begin():
            row = (await session.execute(
                text("UPDATE assist_turns SET last_seq = last_seq + :n, heartbeat_at = now() "
                     "WHERE id = CAST(:id AS uuid) AND status = 'running' "
                     "RETURNING last_seq, stop_requested"),
                {"n": len(lines), "id": turn_id})).first()
            if row is None:
                return True
            await _insert_events(session, turn_id, row.last_seq - len(lines), lines)
            return bool(row.stop_requested)

    async def finish(self, turn_id, status, lines):
        async with self._factory() as session, session.begin():
            await _close(session, turn_id, status, lines)

    async def events_after(self, turn_id, after, limit=PAGE):
        async with self._factory() as session:
            rows = (await session.execute(
                text("SELECT seq, line FROM assist_turn_events "
                     "WHERE turn_id = CAST(:id AS uuid) AND seq > :after "
                     "ORDER BY seq LIMIT :limit"),
                {"id": turn_id, "after": after, "limit": limit})).all()
        return [(row.seq, row.line) for row in rows]

    async def get(self, turn_id):
        async with self._factory() as session:
            row = (await session.execute(
                text(f"SELECT {_COLUMNS} FROM assist_turns WHERE id = CAST(:id AS uuid)"),
                {"id": turn_id})).first()
        return None if row is None else _record(row)

    async def running_turn(self, user_id, conversation_key):
        async with self._factory() as session:
            row = (await session.execute(
                text(f"SELECT {_COLUMNS} FROM assist_turns "
                     "WHERE user_id = CAST(:user_id AS uuid) AND conversation_key = :key "
                     "AND status = 'running'"),
                {"user_id": user_id, "key": conversation_key})).first()
        return None if row is None else _record(row)

    async def request_stop(self, turn_id):
        async with self._factory() as session, session.begin():
            await session.execute(
                text("UPDATE assist_turns SET stop_requested = true "
                     "WHERE id = CAST(:id AS uuid) AND status = 'running'"),
                {"id": turn_id})

    async def give_up(self, turn_id, stale_before, lines):
        async with self._factory() as session, session.begin():
            return await _close(session, turn_id, INTERRUPTED, lines, stale_before)
