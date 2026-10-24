"""The live log, seen marks and notifications against a real Postgres —
the array containment, the upserts, the conflict-skipping insert and the
LISTEN wake-up that the in-memory repositories only imitate."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name

import asyncio
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from testcontainers.postgres import PostgresContainer

from src.domain.live import LiveEvent
from src.domain.notification import Notification
from src.infra.postgres.models import Base, UserModel
from src.infra.postgres.pg_live_repo import PgLiveRepository
from src.infra.postgres.pg_live_source import PgLiveSource
from src.infra.postgres.pg_notification_repo import PgNotificationRepository
from tests.integration.images import POSTGRES_IMAGE

ME, YOU = str(uuid.uuid4()), str(uuid.uuid4())


@pytest.fixture(scope="module")
def database_url():
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        sync_url = pg.get_connection_url()
        engine = sa.create_engine(sync_url)
        Base.metadata.create_all(engine)
        with Session(engine) as s:
            for uid, name in ((ME, "me"), (YOU, "you")):
                s.add(UserModel(id=uid, email=f"{name}@test.gmr", name=name))
            s.commit()
        engine.dispose()
        yield sync_url.replace("postgresql+psycopg2://", "postgresql+asyncpg://")


@pytest.fixture()
async def session(database_url):
    engine = create_async_engine(database_url)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        yield s
    await engine.dispose()


# pylint: disable-next=too-many-arguments
def _event(entity_id, *, by=YOU, audience=(ME, YOU), entity_type="data_query",
           action="updated", topic="p1"):
    return LiveEvent(topic_type="data_project", topic_id=topic, entity_type=entity_type,
                     entity_id=entity_id, action=action, actor_id=by, audience=list(audience))


async def test_the_log_the_marks_and_erasure(session):
    # The module's tests share one database and run in any order: everything
    # here is measured from where this test started, under a topic of its own.
    repo = PgLiveRepository(session)
    topic = f"p-{uuid.uuid4()}"
    _, start = await repo.bounds()
    first = await repo.append(_event("q1", topic=topic))
    await repo.append(_event("q2", by=ME, topic=topic))
    await repo.append(_event("q3", audience=(YOU,), topic=topic))
    assert first.seq is not None and first.created_at is not None

    _, newest = await repo.bounds()
    assert newest - start == 3
    assert [e.entity_id for e in await repo.since(first.seq, 10)
            if e.topic_id == topic] == ["q2", "q3"]

    def mine(changes):
        return [c.entity_id for c in changes if c.topic_id == topic]

    assert mine(await repo.changes_for(ME, ["data_project"], 100)) == ["q2", "q1"]
    await repo.mark_seen(ME, [("data_query", "q1"), ("data_query", "nope")])
    assert await repo.seen(ME, [("data_query", "q1"), ("data_query", "q2")]) == {
        ("data_query", "q1"): first.seq}

    again = await repo.append(_event("q1", topic=topic))
    [q1] = [c for c in await repo.changes_for(ME, ["data_project"], 100)
            if c.entity_id == "q1" and c.topic_id == topic]
    assert q1.seq == again.seq

    await repo.append(_event(topic, entity_type="data_project", action="deleted", topic=topic))
    assert mine(await repo.changes_for(ME, ["data_project"], 100)) == []

    await repo.forget_user(YOU)
    await session.commit()
    remaining = await repo.since(0, 1000)
    assert all(e.actor_id != YOU and YOU not in e.audience for e in remaining)


async def test_a_failed_append_leaves_the_session_usable(session):
    repo = PgLiveRepository(session)
    bad = _event("q9")
    bad.actor_id = "not-a-uuid"
    with pytest.raises(Exception):  # pylint: disable=broad-exception-raised
        await repo.append(bad)
    # The savepoint took the failure; the session carries on.
    assert (await repo.append(_event("q10"))).seq is not None


async def test_listen_wakes_the_hub_source(database_url, session):
    source = PgLiveSource(database_url)
    await source.start()
    try:
        _, before = await source.bounds()
        waiter = asyncio.create_task(source.wait(10))
        await asyncio.sleep(0.2)
        await PgLiveRepository(session).append(_event("q-listen"))
        started = asyncio.get_running_loop().time()
        await waiter
        assert asyncio.get_running_loop().time() - started < 5
        assert [e.entity_id for e in await source.since(before, 10)] == ["q-listen"]
        await source.housekeeping()
    finally:
        await source.close()


async def test_notifications(session):
    repo = PgNotificationRepository(session)
    one = Notification(user_id=ME, reason="your_discussion", subject_id="d1", object_id="p1",
                       actor_id=YOU, data={"title": "T"})
    made = await repo.add_many([one, Notification(user_id=YOU, reason="joined_discussion",
                                                  subject_id="d1", object_id="p1")])
    assert len(made) == 2
    # The same post again (published, held, published): nobody is told twice.
    assert await repo.add_many([one]) == []

    [mine] = await repo.list_for_user(ME, limit=10)
    assert (mine.reason, mine.data) == ("your_discussion", {"title": "T"})
    assert await repo.list_for_user(ME, limit=10, before=(mine.created_at, mine.id)) == []
    assert await repo.unread_count(ME) == 1
    assert await repo.mark_read(ME, subject_id="d1") == 1
    assert await repo.unread_count(ME) == 0
    assert sorted(await repo.withdraw("p1")) == sorted([ME, YOU])
