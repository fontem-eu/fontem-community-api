"""An audit entry that cannot be written must not take the change with it.

ActivityService.record promises that "an audit failure must not roll back
the thing being audited". It caught the exception, but the failed flush had
already broken the request's transaction: the session could only be rolled
back, so the change being audited was lost at the end of the request, after
the response had reported success. The entry is now written under a
savepoint, and a failure undoes the entry alone.
"""
# pylint: disable=redefined-outer-name
from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.domain.activity import ActivityEvent
from src.infra.postgres.models import UserModel
from src.infra.postgres.pg_activity_repo import PgActivityRepository


@pytest.fixture()
def database_url(_postgres):  # pylint: disable=unused-argument
    return os.environ["DATABASE_URL"]


async def _change_survives_a_failed_entry(url: str) -> tuple[bool, int]:
    engine = create_async_engine(url)
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        uid = str(uuid.uuid4())
        async with sessions() as session:
            # The change being audited...
            session.add(UserModel(id=uid, email=f"{uid[:8]}@audit.test", name="Audited"))
            await session.flush()
            # ...and an entry the database refuses (no such actor).
            refused = False
            try:
                await PgActivityRepository(session).record(ActivityEvent(
                    actor_id=str(uuid.uuid4()), entity_type="request", entity_id="",
                    action="post", summary="POST /somewhere"))
            except Exception:  # pylint: disable=broad-exception-caught
                refused = True
            await session.commit()
        async with sessions() as session:
            kept = (await session.execute(
                text("SELECT count(*) FROM users WHERE id = :id"), {"id": uid})).scalar_one()
        return refused, kept
    finally:
        await engine.dispose()


def test_a_refused_entry_leaves_the_change_in_place(database_url):
    refused, kept = asyncio.run(_change_survives_a_failed_entry(database_url))
    assert refused, "the entry should have been refused by the foreign key"
    assert kept == 1


async def _entry_lands(url: str) -> int:
    engine = create_async_engine(url)
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        uid = str(uuid.uuid4())
        async with sessions() as session:
            session.add(UserModel(id=uid, email=f"{uid[:8]}@audit.test", name="Actor"))
            await session.flush()
            await PgActivityRepository(session).record(ActivityEvent(
                actor_id=uid, entity_type="request", entity_id="",
                action="post", summary="POST /somewhere"))
            await session.commit()
        async with sessions() as session:
            return (await session.execute(
                text("SELECT count(*) FROM activity_log WHERE actor_id = :id"), {"id": uid})).scalar_one()
    finally:
        await engine.dispose()


def test_an_accepted_entry_still_lands_with_the_change(database_url):
    assert asyncio.run(_entry_lands(database_url)) == 1
