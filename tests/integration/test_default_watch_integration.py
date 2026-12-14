"""Default watches against a real Postgres: a sign-up survives their failure.

In memory a failed write is just an exception. In Postgres it leaves the
session's transaction aborted, and the next query of the same request fails.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import asyncio
from uuid import uuid4

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.domain.user import User
from src.infra.postgres.pg_feed_repo import PgFeedRepository
from src.infra.postgres.pg_named_query_repo import PgNamedQueryRepository
from src.infra.postgres.pg_user_repo import PgUserRepository
from src.services.briefing_service import BriefingService
# The fixture, reused; pytest finds it by name.
from tests.integration.test_migrations_integration import migrated_url  # pylint: disable=unused-import


def test_a_failed_default_watch_leaves_the_request_usable(migrated_url):
    async def sign_up():
        engine = create_async_engine(migrated_url.replace("postgresql://", "postgresql+asyncpg://"))
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            users, feed = PgUserRepository(session), PgFeedRepository(session)
            briefings = BriefingService(catalogue=PgNamedQueryRepository(session), feed=feed)
            await briefings.give_defaults(str(uuid4()))   # no such user: the insert is refused
            user = await users.upsert(User(id=str(uuid4()), email="a@example.eu", name="A"))
            await briefings.give_defaults(user.id)
            watch, = await briefings.list_watches(user.id)
            changed = await briefings.adjust_watch(user.id, watch.id, volume=9)
            lags = [q.lag_days for g in await briefings.list_briefings() for q in g.queries]
        await engine.dispose()
        return watch, changed, lags

    watch, changed, lags = asyncio.get_event_loop().run_until_complete(sign_up())
    assert (watch.origin, watch.volume_per_week, watch.nuts) == ("default", 5, ["EU"])
    assert (changed.origin, changed.volume_per_week) == ("reader", 9)
    assert lags == [35]
