"""ask_queries, answers and answer_revisions on a real Postgres: the
migrations build what the models say, and the repositories' round trips work
against them (src/ask/repository.py, src/ask/answers.py)."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from datetime import date, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from testcontainers.postgres import PostgresContainer

from src.ask.allowance import QUESTION, Allowance, AllowanceRepository, Window
from src.assistant.spending import SpendRepository
from src.ask.answers import AnswerRepository
from src.ask.repository import AskRepository
from src.infra.postgres.models import (
    AnswerModel, AnswerRevisionModel, AskAllowanceSpendModel, AskQueryModel,
    AssistDailySpendModel, UserModel,
)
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


@pytest.mark.parametrize("model", [AskQueryModel, AnswerModel, AnswerRevisionModel,
                                   AskAllowanceSpendModel, AssistDailySpendModel])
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


def _asyncpg(url: str) -> str:
    return url.replace("postgresql://", "postgresql+asyncpg://")


def _alembic(url: str, *args: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        env={**os.environ, "DATABASE_URL": _asyncpg(url)},
        capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def _a_user(url: str) -> str:
    name = uuid.uuid4().hex[:10]
    engine = sa.create_engine(url)
    with engine.begin() as conn:
        user_id = conn.execute(sa.text(
            "INSERT INTO users (id, email, name, password_hash, failed_login_attempts) "
            "VALUES (gen_random_uuid(), :e, :n, 'x', 0) RETURNING id"),
            {"e": f"{name}@example.com", "n": name}).scalar()
    engine.dispose()
    return str(user_id)


def test_a_visitors_answers_are_found_by_key_browsed_by_admins_and_claimed(url):
    owner = _a_user(url)

    async def scenario():
        engine = create_async_engine(_asyncpg(url))
        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                repo = AnswerRepository(session)

                async def made(**fields):
                    answer = await repo.create(question="q?", route="research", **fields)
                    await repo.add_revision(
                        answer, body_md="a", charts=[], verdicts=[], gaps=[], grounding={},
                        instruction="", requested_by=None, requested_as="asker", model="m")
                    return answer.id

                mine = await made(visitor_key_hash="key-a")
                other = await made(visitor_key_hash="key-b")
                a_users = await made(owner_id=owner)
                empty = await repo.create(question="never written", route="research",
                                          visitor_key_hash="key-a")
                await repo.commit()
                by_key = [a.id for a in await repo.of_visitor("key-a", 100)]
                browsed = {a.id for a in await repo.anonymous(100)}
                claimed = await repo.claim("key-a", owner)
                await repo.commit()
                owned = {a.id for a in await repo.owned(owner, 100)}
                after = {a.id for a in await repo.anonymous(100)}
                return mine, other, a_users, empty.id, by_key, browsed, claimed, owned, after
        finally:
            await engine.dispose()

    mine, other, a_users, empty, by_key, browsed, claimed, owned, after = asyncio.run(scenario())
    assert by_key == [mine], "by the key, and only what has text"
    assert mine in browsed and other in browsed
    assert a_users not in browsed and empty not in browsed
    assert claimed == 2, "the empty one goes with it, though nothing lists it"
    assert owned == {mine, a_users}
    assert other in after and mine not in after


def test_the_allowance_counts_in_postgres_and_two_at_once_cannot_take_the_last(url):
    windows = (Window("day", timedelta(days=1), 3),)
    subject = uuid.uuid4().hex

    async def scenario():
        engine = create_async_engine(_asyncpg(url))

        async def spend():
            async with AsyncSession(engine, expire_on_commit=False) as session:
                return await Allowance(AllowanceRepository(session), windows).spend(
                    subject, QUESTION)

        try:
            results = await asyncio.gather(*[spend() for _ in range(8)])
            async with AsyncSession(engine, expire_on_commit=False) as session:
                status = await Allowance(AllowanceRepository(session), windows).status(subject)
            return results, status
        finally:
            await engine.dispose()

    results, status = asyncio.run(scenario())
    assert sum(r is None for r in results) == 3
    assert all(r.spent for r in results if r is not None)
    assert status.spent

    engine = sa.create_engine(url)
    with engine.connect() as conn:
        count = conn.execute(sa.text(
            "SELECT count(*) FROM ask_allowance_spends WHERE subject = :s"), {"s": subject}).scalar()
    engine.dispose()
    assert count == 3


def test_the_migration_leaves_no_visitor_answer_public_and_goes_both_ways(url):
    """From 037, holding what production could hold, up to head."""
    owner = _a_user(url)
    _alembic(url, "downgrade", "037")
    engine = sa.create_engine(url)
    try:
        ids = {}
        with engine.begin() as conn:
            for name, visibility, who in (("public", "public", None), ("held", "pending", None),
                                          ("removed", "removed", None),
                                          ("users", "public", owner)):
                ids[name] = str(uuid.uuid4())
                conn.execute(sa.text(
                    "INSERT INTO answers (id, owner_id, question, route, visibility, published_at) "
                    "VALUES (:i, :o, 'q', 'research', :v, now())"),
                    {"i": ids[name], "o": who, "v": visibility})
        _alembic(url, "upgrade", "head")
        with engine.connect() as conn:
            rows = {str(r[0]): (r[1], r[2] is None) for r in conn.execute(sa.text(
                "SELECT id, visibility, published_at FROM answers WHERE id::text = ANY(:i)"),
                {"i": list(ids.values())})}
            columns = {c["name"] for c in sa.inspect(conn).get_columns("answers")}
    finally:
        engine.dispose()
    assert rows[ids["public"]] == ("private", True)
    assert rows[ids["held"]] == ("private", True)
    assert rows[ids["removed"]][0] == "removed"
    assert rows[ids["users"]] == ("public", False), "a user's published answer stays published"
    assert "visitor_key_hash" in columns


def test_two_turns_finishing_together_both_count(url):
    """The upsert has to add to the row, in the database, or one is lost."""
    user_id = str(uuid.uuid4())
    day = date(2026, 11, 4)

    async def scenario():
        engine = create_async_engine(_asyncpg(url))

        async def charge(micro_eur):
            async with AsyncSession(engine, expire_on_commit=False) as session:
                repo = SpendRepository(session)
                await repo.add(user_id, day, micro_eur)
                await repo.forget_before(user_id, date(2026, 10, 4))
                await repo.commit()

        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                session.add(UserModel(id=user_id, email=f"{user_id}@example.org"))
                await session.flush()
                session.add(AssistDailySpendModel(user_id=user_id, day=date(2026, 9, 1),
                                                  micro_eur=9))
                await session.commit()
            await asyncio.gather(*[charge(1000) for _ in range(8)])
            async with AsyncSession(engine, expire_on_commit=False) as session:
                repo = SpendRepository(session)
                return (await repo.spent_on(user_id, day),
                        await repo.spent_on(user_id, date(2026, 9, 1)),
                        await repo.spent_on(user_id, date(2026, 11, 5)))
        finally:
            await engine.dispose()

    assert asyncio.run(scenario()) == (8000, 0, 0)
