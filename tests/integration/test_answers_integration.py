"""ask_queries, answers and answer_revisions on a real Postgres: the
migrations build what the models say, and the repositories' round trips work
against them (src/ask/repository.py, src/ask/answers.py)."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from testcontainers.postgres import PostgresContainer

from src.ask.answers import AnswerRepository
from src.ask.repository import AskRepository
from src.infra.postgres.models import AnswerModel, AnswerRevisionModel, AskQueryModel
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


@pytest.mark.parametrize("model", [AskQueryModel, AnswerModel, AnswerRevisionModel])
def test_the_migration_builds_the_models_columns(url, model):
    engine = sa.create_engine(url)
    try:
        migrated = {c["name"] for c in sa.inspect(engine).get_columns(model.__tablename__)}
    finally:
        engine.dispose()
    assert migrated == {c.name for c in model.__table__.columns}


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


def _async(url):
    return create_async_engine(url.replace("postgresql://", "postgresql+asyncpg://"))


def test_an_answer_keeps_its_revisions_and_its_visibility(url):
    async def scenario():
        engine = _async(url)
        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                repo = AnswerRepository(session)
                answer = await repo.create(owner_id=None, question="How many?",
                                           route="research", visibility="public")
                for n in (1, 2):
                    await repo.add_revision(answer, body_md=f"Version {n}.", charts=[],
                                            verdicts=[], gaps=[], grounding={},
                                            instruction="" if n == 1 else "Again.",
                                            requested_by=None, requested_as="asker",
                                            model="m")
                held = await repo.create(owner_id=None, question="Held?", route="research",
                                         visibility="pending")
                await repo.add_revision(held, body_md="Held.", requested_as="asker")
                await repo.commit()
                answer_id = answer.id
            async with AsyncSession(engine) as session:
                repo = AnswerRepository(session)
                got = await repo.get(answer_id)
                revisions = [(r.n, r.body_md) for r in await repo.revisions(answer_id)]
                public = [a.id for a in await repo.with_visibility("public", 10)]
                index = [i for i, _ in await repo.public_index()]
                missing = await repo.get("not-a-uuid")
                await repo.delete(answer_id)
                await repo.commit()
                gone = await repo.revisions(answer_id)
            return got.revision, revisions, public == index == [answer_id], missing, gone
        finally:
            await engine.dispose()

    assert asyncio.run(scenario()) == (2, [(1, "Version 1."), (2, "Version 2.")], True, None, [])


def test_the_visibility_is_constrained(url):
    engine = sa.create_engine(url)
    try:
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
            conn.execute(sa.text(
                "INSERT INTO answers (id, question, route, visibility) "
                "VALUES (gen_random_uuid(), 'q', 'research', 'secret')"))
    finally:
        engine.dispose()
