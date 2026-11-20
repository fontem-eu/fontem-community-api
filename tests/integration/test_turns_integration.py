"""Turns that outlive their request, on a real Postgres: migration 043 and
src/assistant/pg_turns.py.

What the in-memory store cannot show: the partial unique index that allows one
running turn per conversation, events numbered across several writes in their
own transactions, the heartbeat compared in SQL, the purge, and that deleting
an account takes its turns and their events with it.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from testcontainers.postgres import PostgresContainer

from src.assistant.pg_turns import PgTurnStore
from src.assistant.service import ChatRequest
from src.assistant.tool_runtime import _sse
from src.assistant.turns import (
    DONE, INTERRUPTED, STOPPED, Timing, TurnInProgress, TurnRunner,
)
from tests.integration.images import POSTGRES_IMAGE

FAST = Timing(flush_seconds=0.02, heartbeat_seconds=0.1, stale_seconds=5.0,
              poll_seconds=0.02, keepalive_seconds=5.0, max_seconds=10.0)


def _alembic(url: str, *args: str) -> None:
    env = {**os.environ,
           "DATABASE_URL": url.replace("postgresql://", "postgresql+asyncpg://")}
    proc = subprocess.run([sys.executable, "-m", "alembic", *args],
                          env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"alembic {' '.join(args)} failed:\n{proc.stderr}"


@pytest.fixture(scope="module")
def database():
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        url = pg.get_connection_url().replace("postgresql+psycopg2://", "postgresql://")
        sync = sa.create_engine(url)
        with sync.begin() as conn:
            conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pgcrypto"))
        _alembic(url, "upgrade", "head")
        sync.dispose()
        yield url


@pytest.fixture()
def pg(database):
    """(run, store, a user id) over the migrated database."""
    engine = create_async_engine(database.replace("postgresql://", "postgresql+asyncpg://"))
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    loop = asyncio.new_event_loop()
    user = str(uuid.uuid4())

    def run(coro):
        return loop.run_until_complete(coro)

    async def make_user():
        async with factory() as session, session.begin():
            await session.execute(sa.text(
                "INSERT INTO users (id, email, name, trust_level, created_at, "
                "failed_login_attempts) VALUES (CAST(:id AS uuid), :email, 'T', "
                "'contributor', now(), 0)"), {"id": user, "email": f"{user}@test.com"})

    run(make_user())
    yield run, PgTurnStore(factory), user, factory
    run(engine.dispose())
    loop.close()


def _ago(seconds: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(seconds=seconds)


def _begin(store, user, key="chat:a", stale=60.0):
    return store.begin(user, key, stale_before=_ago(stale), purge_before=_ago(86400))


def _lines(n: int, start: int = 1) -> list[str]:
    return [_sse("chunk", {"text": f"part {i}"}) for i in range(start, start + n)]


def test_events_are_numbered_across_writes_and_read_from_any_point(pg):
    run, store, user, _ = pg
    turn = run(_begin(store, user))
    assert run(store.append(turn.id, _lines(2))) is False
    assert run(store.append(turn.id, [])) is False  # a heartbeat alone
    run(store.finish(turn.id, DONE, _lines(1, start=3)))
    assert [seq for seq, _ in run(store.events_after(turn.id, 0))] == [1, 2, 3]
    assert run(store.events_after(turn.id, 2)) == [(3, _lines(1, start=3)[0])]
    record = run(store.get(turn.id))
    assert (record.status, record.last_seq, record.user_id) == (DONE, 3, user)


def test_one_running_turn_per_conversation(pg):
    run, store, user, _ = pg
    turn = run(_begin(store, user, "chat:one"))
    with pytest.raises(TurnInProgress) as refused:
        run(_begin(store, user, "chat:one"))
    assert refused.value.turn_id == turn.id
    assert run(store.running_turn(user, "chat:one")).id == turn.id
    run(_begin(store, user, "chat:other"))
    run(store.finish(turn.id, DONE, []))
    assert run(store.running_turn(user, "chat:one")) is None
    run(_begin(store, user, "chat:one"))


def test_a_closed_turn_takes_no_more_events_and_says_stop(pg):
    run, store, user, _ = pg
    turn = run(_begin(store, user, "chat:closed"))
    run(store.finish(turn.id, DONE, []))
    assert run(store.append(turn.id, _lines(1))) is True
    run(store.finish(turn.id, STOPPED, _lines(1)))
    assert run(store.events_after(turn.id, 0)) == []
    assert run(store.get(turn.id)).status == DONE


def test_a_stop_request_is_read_back_by_the_next_write(pg):
    run, store, user, _ = pg
    turn = run(_begin(store, user, "chat:stop"))
    run(store.request_stop(turn.id))
    assert run(store.append(turn.id, [])) is True


def test_a_turn_with_a_dead_heartbeat_is_given_up_and_frees_its_conversation(pg):
    run, store, user, factory = pg
    turn = run(_begin(store, user, "chat:dead"))
    assert run(store.give_up(turn.id, _ago(60), [])) is False  # still alive

    async def age():
        async with factory() as session, session.begin():
            await session.execute(sa.text(
                "UPDATE assist_turns SET heartbeat_at = now() - interval '10 minutes' "
                "WHERE id = CAST(:id AS uuid)"), {"id": turn.id})

    run(age())
    fresh = run(_begin(store, user, "chat:dead"))
    old = run(store.get(turn.id))
    assert old.status == INTERRUPTED and fresh.running
    assert [line.split("\n")[0] for _, line in run(store.events_after(turn.id, 0))] == [
        "event: error", "event: done"]


def test_turns_that_ended_a_day_ago_are_purged_with_their_events(pg):
    run, store, user, factory = pg
    turn = run(_begin(store, user, "chat:old"))
    run(store.finish(turn.id, DONE, _lines(2)))

    async def backdate():
        async with factory() as session, session.begin():
            await session.execute(sa.text(
                "UPDATE assist_turns SET finished_at = now() - interval '2 days' "
                "WHERE id = CAST(:id AS uuid)"), {"id": turn.id})

    run(backdate())
    run(_begin(store, user, "chat:new"))
    assert run(store.get(turn.id)) is None
    assert run(store.events_after(turn.id, 0)) == []


def test_deleting_the_account_deletes_its_turns(pg):
    run, store, user, factory = pg
    turn = run(_begin(store, user, "chat:gdpr"))
    run(store.append(turn.id, _lines(1)))

    async def delete_user():
        async with factory() as session, session.begin():
            await session.execute(sa.text("DELETE FROM users WHERE id = CAST(:id AS uuid)"),
                                  {"id": user})

    run(delete_user())
    assert run(store.get(turn.id)) is None
    assert run(store.events_after(turn.id, 0)) == []


class _Turn:
    def __init__(self) -> None:
        self.release = asyncio.Event()

    async def turn(self, _req):
        yield _sse("chunk", {"text": "first"})
        await self.release.wait()
        yield _sse("chunk", {"text": "second"})


def test_the_runner_on_postgres_from_start_to_a_reconnect(pg):
    run, store, user, _ = pg
    fake = _Turn()

    @contextlib.asynccontextmanager
    async def open_service():
        yield fake

    runner = TurnRunner(store, open_service, FAST)
    req = ChatRequest(user_id=user, conversation_key="chat:runner", message="hi",
                      context_block="")

    async def scenario():
        turn = await runner.start(req)
        follower = runner.follow(turn.id)
        first = await anext(follower)
        await follower.aclose()  # the connection drops
        fake.release.set()
        async with asyncio.timeout(10):
            rest = [line async for line in runner.follow(turn.id, after=1)]
        return turn, first, rest

    turn, first, rest = run(scenario())
    assert first.endswith("id: 1\n\n")
    assert [b.split("\n")[0] for b in rest] == ["event: chunk", "event: done"]
    assert run(store.get(turn.id)).status == DONE
