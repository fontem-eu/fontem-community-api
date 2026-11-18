"""The AI audit record against a real Postgres: migration 040 and the SQL.

Two things the in-memory twin cannot show. The migration copies visitors'
earlier questions from ask_queries and leaves signed-in users' alone, which only
runs on a database that had questions before it. And the summary is aggregate
SQL — FILTER clauses, percentile_cont, a per-day group in UTC — whose numbers
must match the twin the unit tests hold the API to, so the same rows go through
both and the answers are compared.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from testcontainers.postgres import PostgresContainer

from src.domain.ai_audit import AiAuditCursor, AiAuditFilter
from src.infra.memory.mem_ai_audit_repo import InMemoryAiAudit
from src.infra.postgres.pg_ai_audit_repo import PgAiAuditRepository, PgAuditStore
from tests.integration.images import POSTGRES_IMAGE

NOW = datetime.now(timezone.utc).replace(microsecond=0)
USER = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
OPEN_ANSWER = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
CLAIMED_ANSWER = "cccccccc-cccc-cccc-cccc-cccccccccccc"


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
        _alembic(url, "upgrade", "039")
        with sync.begin() as conn:
            conn.execute(sa.text(
                "INSERT INTO users (id, email, name, trust_level, created_at, "
                "failed_login_attempts) VALUES (:id, 'asker@test.com', 'Asker', "
                "'contributor', now(), 0)"), {"id": USER})
            for answer, owner in ((OPEN_ANSWER, None), (CLAIMED_ANSWER, USER)):
                conn.execute(sa.text(
                    "INSERT INTO answers (id, owner_id, question, route) "
                    "VALUES (:id, :owner, 'q', 'research')"), {"id": answer, "owner": owner})
            for user, query, status, answer in (
                    (None, "visitor answered", "answered", OPEN_ANSWER),
                    (None, "visitor routed", "routed", None),
                    (None, "visitor refused", "refused", None),
                    (None, "visitor then signed in", "answered", CLAIMED_ANSWER),
                    (None, "visitor deleted it", "answered", None),
                    (USER, "signed-in private", "answered", None)):
                conn.execute(sa.text(
                    "INSERT INTO ask_queries (id, user_id, query, route, route_layer, status, "
                    "answer, answer_id, created_at, finished_at) VALUES (gen_random_uuid(), :u, "
                    ":q, 'research', 'examples', :s, 'an answer', :a, :c, :f)"),
                    {"u": user, "q": query, "s": status, "a": answer,
                     "c": NOW - timedelta(hours=1),
                     "f": NOW - timedelta(hours=1) + timedelta(seconds=12)})
        _alembic(url, "upgrade", "head")
        with sync.begin() as conn:
            copied = conn.execute(sa.text(
                "SELECT question, status, asker, duration_ms, details->>'copied_from' "
                "FROM ai_interactions ORDER BY question")).all()
            earlier = conn.execute(sa.text("SELECT bool_or(reviewable) FROM answers")).scalar()
            later = conn.execute(sa.text(
                "INSERT INTO answers (id, question, route) VALUES (gen_random_uuid(), 'new', "
                "'research') RETURNING reviewable")).scalar()
        sync.dispose()
        yield url, copied, (earlier, later)


@pytest.fixture()
def pg(database):
    """(run, store, repository) over the migrated database."""
    engine = create_async_engine(database[0].replace("postgresql://", "postgresql+asyncpg://"))
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    loop = asyncio.new_event_loop()
    session = factory()

    def run(coro):
        return loop.run_until_complete(coro)

    yield run, PgAuditStore(factory), PgAiAuditRepository(session)
    run(session.close())
    run(engine.dispose())
    loop.close()


def test_the_migration_copies_visitors_questions_only(database):
    # Read straight after the upgrade, before any other test writes the table.
    assert database[1] == [("visitor answered", "ok", "visitor", 12000, "ask_queries"),
                    ("visitor refused", "refused", "visitor", 12000, "ask_queries"),
                    ("visitor routed", "routed", "visitor", 12000, "ask_queries")]


def test_only_answers_written_from_now_on_are_open_to_administrators(database):
    assert database[2] == (False, True)


def _rows():
    def row(i, **fields):
        return {"surface": "chat", "asker": "visitor", "question": f"q{i}", "reply": "r",
                "created_at": NOW - timedelta(minutes=i), "finished_at": NOW, "details": {},
                "tools": [], "status": "ok", **fields}
    return [
        row(1, duration_ms=1000, model="m1"),
        row(2, surface="ask", duration_ms=3000, model="m1", cost_micro_eur=50,
            reply="about a TENDER"),
        row(3, asker="user", user_id=USER, duration_ms=9000, model="m2", status="error",
            cost_micro_eur=25, tokens_in=100, tokens_out=10),
        row(4, surface="ask", status="routed"),
        row(5, surface="ask_revision", asker="user", user_id=USER, duration_ms=2000,
            model="m1", status="cancelled"),
        row(6, created_at=NOW - timedelta(days=3), duration_ms=500, model="m2"),
    ]


def test_the_sql_and_its_twin_agree(pg):
    run, store, repo = pg
    run(repo._session.execute(sa.text("DELETE FROM ai_interactions")))  # pylint: disable=protected-access
    run(repo._session.commit())  # pylint: disable=protected-access
    twin = InMemoryAiAudit()
    for row in _rows():
        ident = str(uuid.uuid4())
        run(store.add({**row, "id": ident}))
        run(twin.add({**row, "id": ident}))
    since = NOW - timedelta(days=6)
    got, want = run(repo.summary(since=since)), run(twin.summary(since=since))
    assert got == want
    assert got["totals"]["p95_ms"] == 8100 and got["totals"]["users"] == 1

    for flt in (AiAuditFilter(), AiAuditFilter(surface="ask"), AiAuditFilter(asker="user"),
                AiAuditFilter(status="error"), AiAuditFilter(user_id=USER),
                AiAuditFilter(text="tender"), AiAuditFilter(text="100%_")):
        assert [r.id for r in run(repo.page(flt, before=None, limit=50))] == [
            r.id for r in run(twin.page(flt, before=None, limit=50))], flt

    first = run(repo.page(AiAuditFilter(), before=None, limit=2))
    after = run(repo.page(AiAuditFilter(), before=AiAuditCursor(
        first[-1].created_at, first[-1].id), limit=50))
    assert [r.question for r in first + after] == ["q1", "q2", "q3", "q4", "q5", "q6"]

    detail = run(repo.get(first[0].id))
    assert detail.question == "q1" and detail.user_email is None
    signed_in = next(r for r in after if r.question == "q3")
    assert (signed_in.user_email, signed_in.user_name) == ("asker@test.com", "Asker")


def test_expired_records_are_deleted(pg):
    run, store, repo = pg
    run(store.add({"surface": "chat", "asker": "visitor", "question": "ancient",
                   "created_at": NOW - timedelta(days=400)}))
    assert run(store.purge_before(NOW - timedelta(days=365))) >= 1
    assert not run(repo.page(AiAuditFilter(text="ancient"), before=None, limit=5))
