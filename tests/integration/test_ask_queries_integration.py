"""ask_queries on a real Postgres: the migration builds what the model says,
and the repository's round trip works against it (src/ask/repository.py)."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from testcontainers.postgres import PostgresContainer

from src.ask.repository import AskRepository
from src.infra.postgres.models import AskQueryModel
from tests.integration.images import POSTGRES_IMAGE


@pytest.fixture(scope="module", name="url")
def _url():
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        url = pg.get_connection_url().replace("postgresql+psycopg2://", "postgresql://")
        engine = sa.create_engine(url)
        with engine.begin() as conn:
            conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pgcrypto"))
        engine.dispose()
        proc = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            env={**os.environ, "DATABASE_URL": url.replace("postgresql://", "postgresql+asyncpg://")},
            capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr
        yield url


def test_the_migration_builds_the_models_columns(url):
    engine = sa.create_engine(url)
    try:
        migrated = {c["name"] for c in sa.inspect(engine).get_columns("ask_queries")}
    finally:
        engine.dispose()
    assert migrated == {c.name for c in AskQueryModel.__table__.columns}


def test_a_query_is_kept_and_finished(url):
    async def scenario():
        engine = create_async_engine(url.replace("postgresql://", "postgresql+asyncpg://"))
        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                repo = AskRepository(session)
                row = await repo.create(user_id=None, query="How many?", route="research",
                                        route_layer="examples", route_confidence=0.2,
                                        status="answering", model="minimax-m3")
                await repo.commit()
                await repo.finish(row.id, status="answered", answer="1,234.",
                                  verdicts=[], gaps=[{"missing": "x", "dataset": ""}],
                                  grounding={"checked": 1, "traced": 1, "untraced": []},
                                  charts=[], story_id=None)
                await repo.commit()
            async with AsyncSession(engine) as session:
                got = await AskRepository(session).get(row.id)
                return got.status, got.answer, got.gaps, got.finished_at is not None
        finally:
            await engine.dispose()

    assert asyncio.run(scenario()) == ("answered", "1,234.", [{"missing": "x", "dataset": ""}], True)
