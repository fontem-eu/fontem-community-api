"""Refresh-token families against a real Postgres: a write is everyone's to
see once the call returns.

dishka closes a request's scope, and with it commits the request's session,
after the response has gone out. A repository write left to that teardown is
therefore not yet committed when the client reads the answer. A password
reset said "done" while the account's sessions were still alive, and a client
that refreshed at once was let in (smoke RESET-03, intermittently since
2026-12-05 08:20). Each case below checks the write from a second
connection, which sees only what was committed.
"""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from testcontainers.postgres import PostgresContainer

from src.infra.postgres.models import Base, UserModel
from src.infra.postgres.pg_refresh_token_repo import PgRefreshTokenRepository
from src.repositories.refresh_token_repository import RefreshTokenFamily
from tests.integration.images import POSTGRES_IMAGE

USER = str(uuid.uuid4())


@pytest.fixture(scope="module")
def database_url():
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        sync_url = pg.get_connection_url()
        engine = sa.create_engine(sync_url)
        Base.metadata.create_all(engine)
        with Session(engine) as s:
            s.add(UserModel(id=USER, email="sessions@test.gmr", name="sessions"))
            s.commit()
        engine.dispose()
        yield sync_url.replace("postgresql+psycopg2://", "postgresql+asyncpg://")


@pytest.fixture()
async def sessions(database_url):
    """The request's session (writes) and a way to look from elsewhere."""
    engine = create_async_engine(database_url)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def elsewhere(family_id: str) -> RefreshTokenFamily | None:
        async with factory() as other:
            return await PgRefreshTokenRepository(other).get_by_id(family_id)

    async with factory() as request_session:
        yield PgRefreshTokenRepository(request_session), elsewhere
    await engine.dispose()


def _family(token_hash: str) -> RefreshTokenFamily:
    now = datetime.now(timezone.utc)
    return RefreshTokenFamily(
        id=str(uuid.uuid4()), user_id=USER, current_token_hash=token_hash,
        rotated_at=now, expires_at=now + timedelta(days=30),
    )


async def test_a_new_session_exists_for_everyone_once_created(sessions):
    repo, elsewhere = sessions
    family = await repo.create_family(_family(f"h-{uuid.uuid4()}"))
    assert await elsewhere(family.id) is not None


async def test_a_rotation_is_the_current_token_for_everyone_once_made(sessions):
    repo, elsewhere = sessions
    family = await repo.create_family(_family(f"h-{uuid.uuid4()}"))
    new_hash = f"h-{uuid.uuid4()}"
    assert await repo.rotate(family.id, new_token_hash=new_hash,
                             new_expires_at=datetime.now(timezone.utc) + timedelta(days=30))
    assert (await elsewhere(family.id)).current_token_hash == new_hash


async def test_a_logout_is_final_for_everyone_once_it_returns(sessions):
    repo, elsewhere = sessions
    family = await repo.create_family(_family(f"h-{uuid.uuid4()}"))
    await repo.revoke_family(family.id, "logout")
    assert (await elsewhere(family.id)).revoked_at is not None


async def test_a_reset_ends_every_session_for_everyone_once_it_returns(sessions):
    repo, elsewhere = sessions
    families = [await repo.create_family(_family(f"h-{uuid.uuid4()}")) for _ in range(2)]
    assert await repo.revoke_all_for_user(USER, "password reset") >= 2
    for family in families:
        seen = await elsewhere(family.id)
        assert seen.revoked_at is not None
        assert seen.revoked_reason == "password reset"
