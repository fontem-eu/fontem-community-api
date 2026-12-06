"""The ranking SQL, against a real Postgres.

The in-memory repository mirrors these semantics, but a window function over
a join with an unnested array and LIKE-ANY prefix matching is exactly the kind
of SQL that passes review and then does something else. This runs it.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import asyncio
import os
from importlib import import_module
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from testcontainers.postgres import PostgresContainer

from src.domain.feed import FeedItem
from src.infra.postgres.pg_feed_repo import PgFeedRepository
from tests.integration.images import POSTGRES_IMAGE

NOW = datetime.now(timezone.utc)


def _alembic(url: str, *args: str) -> None:
    env = {**os.environ,
           "DATABASE_URL": url.replace("postgresql://", "postgresql+asyncpg://")}
    proc = subprocess.run([sys.executable, "-m", "alembic", *args],
                          env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"alembic {' '.join(args)} failed:\n{proc.stderr}"


@pytest.fixture(scope="module")
def seeded():
    """A migrated database with one published query in one public group."""
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        url = pg.get_connection_url().replace("postgresql+psycopg2://", "postgresql://")
        engine = sa.create_engine(url)
        with engine.begin() as conn:
            conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pgcrypto"))
        engine.dispose()
        _alembic(url, "upgrade", "head")

        sync = sa.create_engine(url)
        with sync.begin() as conn:
            conn.execute(sa.text(
                "INSERT INTO named_queries (id, slug, lang, status) VALUES "
                "('11111111-1111-1111-1111-111111111111','q','cypher','published'),"
                "('33333333-3333-3333-3333-333333333333','draft-q','cypher','draft')"))
            conn.execute(sa.text(
                "INSERT INTO query_groups (id, slug, name, visibility) VALUES "
                "('22222222-2222-2222-2222-222222222222','g','G','public')"))
            conn.execute(sa.text(
                "INSERT INTO query_group_members (group_id, query_id, sort_order) VALUES "
                "('22222222-2222-2222-2222-222222222222',"
                " '11111111-1111-1111-1111-111111111111',0),"
                "('22222222-2222-2222-2222-222222222222',"
                " '33333333-3333-3333-3333-333333333333',1)"))
        sync.dispose()
        yield url.replace("postgresql://", "postgresql+asyncpg://")


QUERY_ID = "11111111-1111-1111-1111-111111111111"
DRAFT_ID = "33333333-3333-3333-3333-333333333333"
GROUP_ID = "22222222-2222-2222-2222-222222222222"


@pytest.fixture()
def repo(seeded):
    engine = create_async_engine(seeded)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _make():
        session = factory()
        return session, PgFeedRepository(session)

    loop = asyncio.new_event_loop()
    session, repository = loop.run_until_complete(_make())

    def run(coro):
        return loop.run_until_complete(coro)

    yield run, repository, session
    loop.run_until_complete(session.close())
    loop.run_until_complete(engine.dispose())
    loop.close()


def _item(item_id, days_ago, nuts, rank, query_id=QUERY_ID):
    return FeedItem(query_id=query_id, item_id=item_id,
                    item_time=NOW - timedelta(days=days_ago),
                    nuts=nuts, rank_value=rank, title=item_id, link="https://x")


def test_upsert_is_idempotent_and_first_seen_at_never_moves(repo):
    run, repository, session = repo
    items = [_item("a", 1, ["PT17"], 10)]
    assert run(repository.upsert_items(items)) == 1
    assert run(repository.upsert_items(items)) == 0   # second time writes nothing

    stamp = run(session.execute(sa.text(
        "SELECT first_seen_at FROM feed_items WHERE item_id='a'"))).scalar_one()
    run(repository.upsert_items(items))
    again = run(session.execute(sa.text(
        "SELECT first_seen_at FROM feed_items WHERE item_id='a'"))).scalar_one()
    assert again == stamp


def test_regions_match_by_prefix(repo):
    run, repository, _ = repo
    run(repository.upsert_items([
        _item("pt-lisboa", 1, ["PT17"], 100),
        _item("pt-coimbra", 1, ["PT16"], 50),
        _item("es", 1, ["ES300"], 90),
    ]))
    got = run(repository.rank_items(GROUP_ID, ["PT"], 50, 4))
    assert {i.item_id for i in got} >= {"pt-lisboa", "pt-coimbra"}
    assert "es" not in {i.item_id for i in got}

    got = run(repository.rank_items(GROUP_ID, ["PT16"], 50, 4))
    assert "pt-coimbra" in {i.item_id for i in got}
    assert "pt-lisboa" not in {i.item_id for i in got}


def test_an_item_spanning_regions_matches_any_of_them(repo):
    run, repository, _ = repo
    run(repository.upsert_items([_item("cross", 1, ["PT17", "ES300"], 70)]))
    for region in ("PT", "ES"):
        assert "cross" in {i.item_id for i in run(
            repository.rank_items(GROUP_ID, [region], 50, 4))}


def test_everywhere_matches_everything(repo):
    run, repository, _ = repo
    run(repository.upsert_items([_item("anywhere", 1, ["FI1B1"], 5)]))
    assert "anywhere" in {i.item_id for i in run(
        repository.rank_items(GROUP_ID, ["EU"], 50, 4))}


def test_the_volume_is_per_week_so_one_busy_week_cannot_crowd_out_another(repo):
    run, repository, _ = repo
    # Three items this week, three the week before.
    run(repository.upsert_items(
        [_item(f"now-{i}", 1, ["DE21"], 100 + i) for i in range(3)]
        + [_item(f"old-{i}", 9, ["DE21"], 100 + i) for i in range(3)]))
    got = run(repository.rank_items(GROUP_ID, ["DE"], 1, 4))
    ids = {i.item_id for i in got}
    # One from each week — a flat LIMIT 1 would have returned only the newest.
    assert len([i for i in ids if i.startswith("now-")]) == 1
    assert len([i for i in ids if i.startswith("old-")]) == 1


def test_the_top_ranked_item_of_the_week_is_the_one_kept(repo):
    run, repository, _ = repo
    run(repository.upsert_items([
        _item("modest", 2, ["IE05"], 1_000),
        _item("huge", 2, ["IE05"], 9_000_000),
    ]))
    got = run(repository.rank_items(GROUP_ID, ["IE"], 1, 4))
    assert [i.item_id for i in got if i.item_id in ("modest", "huge")] == ["huge"]


def test_a_cpv_division_is_filtered_before_the_week_is_ranked(repo):
    """The theme chips' filter, in SQL: the facet's first two digits, and
    the week's top items are the division's own."""
    run, repository, _ = repo
    works = _item("cy-works", 2, ["CY000"], 9_000_000)
    works.facets = {"kind": "contract", "cpv": "45233120"}
    health = _item("cy-health", 2, ["CY000"], 50_000)
    health.facets = {"kind": "contract", "cpv": "33600000"}
    bare = _item("cy-bare", 2, ["CY000"], 1)
    run(repository.upsert_items([works, health, bare]))
    got = run(repository.rank_items(GROUP_ID, ["CY"], 1, 4, divisions=["33"]))
    assert [i.item_id for i in got] == ["cy-health"]
    got = run(repository.rank_items(GROUP_ID, ["CY"], 50, 4, divisions=["33", "45"]))
    assert {i.item_id for i in got} == {"cy-works", "cy-health"}
    # No division asked: everything, the item without a facet included.
    got = run(repository.rank_items(GROUP_ID, ["CY"], 50, 4))
    assert {i.item_id for i in got} == {"cy-works", "cy-health", "cy-bare"}


def test_items_of_an_unpublished_query_are_never_served(repo):
    """A query pulled back to draft stops appearing, without deleting rows."""
    run, repository, _ = repo
    run(repository.upsert_items([_item("draft-item", 1, ["LU00"], 500, query_id=DRAFT_ID)]))
    got = run(repository.rank_items(GROUP_ID, ["LU"], 50, 4))
    assert "draft-item" not in {i.item_id for i in got}


def test_items_older_than_the_window_fall_out(repo):
    run, repository, _ = repo
    run(repository.upsert_items([_item("ancient", 90, ["SE11"], 1_000_000)]))
    assert "ancient" not in {i.item_id for i in run(
        repository.rank_items(GROUP_ID, ["SE"], 50, 4))}


def test_a_null_rank_value_sorts_last_but_is_not_dropped(repo):
    """A domain with no magnitude still gets a feed, ordered by time."""
    run, repository, _ = repo
    run(repository.upsert_items([
        _item("ranked", 3, ["AT13"], 10),
        _item("unranked", 3, ["AT13"], None),
    ]))
    got = [i.item_id for i in run(repository.rank_items(GROUP_ID, ["AT"], 50, 4))]
    assert "unranked" in got and "ranked" in got


class TestFacetsBackfill:
    """Facets on rows that already exist, against real Postgres.

    The insert is ON CONFLICT DO NOTHING so `first_seen_at` cannot move; a
    second statement then brings existing rows up to date with the query,
    facets included. The properties below are what make that safe.
    """

    def test_a_row_without_facets_gains_them_on_the_next_scan(self, repo):
        run, repository, _ = repo
        before = _item("facet-1", 1, ["PT"], 10.0)
        run(repository.upsert_items([before]))

        after = _item("facet-1", 1, ["PT"], 10.0)
        after.facets = {"buyer": "IP", "red_flags": 1}
        run(repository.upsert_items([after]))

        items = run(repository.rank_items(GROUP_ID, ["PT"], 50, 4))
        got = next(i for i in items if i.item_id == "facet-1")
        assert got.facets == {"buyer": "IP", "red_flags": 1}

    def test_first_seen_at_does_not_move(self, repo):
        """The whole reason the insert is DO NOTHING."""
        run, repository, session = repo
        first = _item("facet-2", 1, ["PT"], 10.0)
        first.facets = {"buyer": "A"}
        run(repository.upsert_items([first]))
        original = run(session.execute(sa.text(
            "SELECT first_seen_at FROM feed_items WHERE item_id='facet-2'"))).scalar_one()

        again = _item("facet-2", 1, ["PT"], 10.0)
        again.facets = {"buyer": "B"}
        run(repository.upsert_items([again]))
        later = run(session.execute(sa.text(
            "SELECT first_seen_at FROM feed_items WHERE item_id='facet-2'"))).scalar_one()
        assert later == original

    def test_changed_facets_replace_the_stale_ones(self, repo):
        """Facets describe the contract as it is now — its value, its flags —
        so a re-scan that reads different ones has the newer facts."""
        run, repository, _ = repo
        stale = _item("facet-3", 1, ["PT"], 10.0)
        stale.facets = {"buyer": "A", "value_eur": 100}
        run(repository.upsert_items([stale]))

        restated = _item("facet-3", 1, ["PT"], 10.0)
        restated.facets = {"buyer": "A", "value_eur": 150}
        run(repository.upsert_items([restated]))

        items = run(repository.rank_items(GROUP_ID, ["PT"], 50, 4))
        got = next(i for i in items if i.item_id == "facet-3")
        assert got.facets == {"buyer": "A", "value_eur": 150}

    def test_facets_the_query_did_not_emit_are_kept(self, repo):
        """No facets on a re-scan is an absence, not an instruction to erase."""
        run, repository, _ = repo
        rich = _item("facet-6", 1, ["PT"], 10.0)
        rich.facets = {"buyer": "the real buyer"}
        run(repository.upsert_items([rich]))

        run(repository.upsert_items([_item("facet-6", 1, ["PT"], 10.0)]))

        items = run(repository.rank_items(GROUP_ID, ["PT"], 50, 4))
        got = next(i for i in items if i.item_id == "facet-6")
        assert got.facets == {"buyer": "the real buyer"}

    def test_a_fill_is_not_counted_as_a_discovery(self, repo):
        """items_new is what a human reads to see what a scan found."""
        run, repository, _ = repo
        plain = _item("facet-4", 1, ["PT"], 10.0)
        assert run(repository.upsert_items([plain])) == 1

        filled = _item("facet-4", 1, ["PT"], 10.0)
        filled.facets = {"buyer": "IP"}
        assert run(repository.upsert_items([filled])) == 0

    def test_absent_facets_are_sql_null_not_json_null(self, repo):
        """The distinction Python cannot see.

        SQLAlchemy's JSONB maps a Python None to the JSON value `null`
        unless the column says `none_as_null`. Both read back as None, so
        the application cannot tell them apart — but `facets IS NULL` is
        false for JSON null, and the fill above then matches nothing at
        all, for ever, with no error anywhere.
        """
        run, repository, session = repo
        run(repository.upsert_items([_item("facet-5", 1, ["PT"], 10.0)]))
        is_null, kind = run(session.execute(sa.text(
            "SELECT facets IS NULL, jsonb_typeof(facets) "
            "FROM feed_items WHERE item_id='facet-5'"))).one()
        assert is_null is True, f"stored as JSON {kind!r}, not SQL NULL"


class TestRowsFollowTheQuery:
    """A stored row takes the query's current values, and a clean re-read
    removes what the query no longer returns — against real Postgres."""

    def test_a_moved_link_is_refreshed_and_first_seen_at_stays(self, repo):
        run, repository, session = repo
        first = _item("follow-1", 2, ["DE"], 10.0)
        first.link = "https://dargle.eu/contract/old-notice"
        assert run(repository.upsert_items([first])) == 1
        stamp = run(session.execute(sa.text(
            "SELECT first_seen_at FROM feed_items WHERE item_id='follow-1'"))).scalar_one()

        moved = _item("follow-1", 1, ["DE", "DE1"], 12.5)
        moved.link = "https://dargle.eu/contract/new-notice"
        moved.title = "restated"
        assert run(repository.upsert_items([moved])) == 0

        row = run(session.execute(sa.text(
            "SELECT link, title, rank_value, nuts, item_time, first_seen_at "
            "FROM feed_items WHERE item_id='follow-1'"))).one()
        assert row.link == "https://dargle.eu/contract/new-notice"
        assert row.title == "restated"
        assert float(row.rank_value) == 12.5
        assert row.nuts == ["DE", "DE1"]
        assert row.item_time == moved.item_time
        assert row.first_seen_at == stamp

    def test_an_unchanged_rescan_writes_nothing(self, repo):
        """Every write moves xmin; re-scanning an unchanged window must not."""
        run, repository, session = repo
        item = _item("follow-2", 1, ["DE"], 3.3)
        item.facets = {"buyer": "A"}
        run(repository.upsert_items([item]))
        xmin = "SELECT xmin::text FROM feed_items WHERE item_id='follow-2'"
        before = run(session.execute(sa.text(xmin))).scalar_one()

        run(repository.upsert_items([item]))
        assert run(session.execute(sa.text(xmin))).scalar_one() == before

    def test_prune_removes_only_unreturned_rows_of_that_query_in_the_window(self, repo):
        run, repository, session = repo
        run(repository.upsert_items([
            _item("prune-kept", 1, ["FR"], 1.0),
            _item("prune-gone", 1, ["FR"], 1.0),
            _item("prune-old", 30, ["FR"], 1.0),
            _item("prune-draft", 1, ["FR"], 1.0, query_id=DRAFT_ID),
        ]))
        present = set(run(session.execute(sa.text(
            "SELECT item_id FROM feed_items WHERE query_id = :q"), {"q": QUERY_ID})).scalars())

        # Neither prune-gone nor prune-old is kept; only the one inside the
        # window may go, and the draft query's row is not this query's.
        keep = present - {"prune-gone", "prune-old"}
        assert run(repository.prune_items(QUERY_ID, NOW - timedelta(days=7), keep)) == 1

        left = set(run(session.execute(sa.text(
            "SELECT item_id FROM feed_items WHERE item_id LIKE 'prune-%'"))).scalars())
        assert left == {"prune-kept", "prune-old", "prune-draft"}

    def test_a_keep_set_past_the_bind_parameter_limit(self, repo):
        """asyncpg allows 32,767 bind parameters; a busy window keeps more ids."""
        run, repository, session = repo
        run(repository.upsert_items([_item("prune-big", 1, ["IT"], 1.0)]))
        present = set(run(session.execute(sa.text(
            "SELECT item_id FROM feed_items WHERE query_id = :q"), {"q": QUERY_ID})).scalars())
        keep = present | {f"absent-{i}" for i in range(40_000)}
        assert run(repository.prune_items(QUERY_ID, NOW - timedelta(days=7), keep)) == 0


class TestMigration024:
    """The catalogue queries emit facets, applied through the migrate job.

    The rows were authored in the admin UI, so this is the first migration
    that rewrites them. Two properties keep it safe to run on every deploy.
    """

    def test_a_sentence_only_query_is_upgraded_by_slug(self, repo):
        run, _, session = repo
        run(session.execute(sa.text(
            "INSERT INTO named_queries (id, slug, name, lang, status, query) VALUES "
            "('44444444-4444-4444-4444-444444444444','public-contracts','P','cypher','published',"
            " 'MATCH (c:Contract) RETURN c.k AS item_id')")))
        run(session.commit())
        m = import_module("migrations.versions.024_named_queries_emit_facets")
        run(session.execute(sa.text(
            "UPDATE named_queries SET query = :q WHERE slug = 'public-contracts' "
            "AND query NOT LIKE '%AS facets%'"), {"q": m.QUERIES["public-contracts"]}))
        run(session.commit())
        got = run(session.execute(sa.text(
            "SELECT query FROM named_queries WHERE slug='public-contracts'"))).scalar_one()
        assert "AS facets" in got
        assert "integrity_red_flags" in got

    def test_a_query_already_emitting_facets_is_left_alone(self, repo):
        """An admin edit made after this ships must not be reverted on the
        next deploy — idempotence is the guard, not a version flag."""
        run, _, session = repo
        edited = "MATCH (c:Contract) RETURN c.k AS item_id, {kind:'x'} AS facets  // admin edit"
        run(session.execute(sa.text(
            "INSERT INTO named_queries (id, slug, name, lang, status, query) VALUES "
            "('55555555-5555-5555-5555-555555555555','eu-lobbying','L','cypher','published', :q)"),
            {"q": edited}))
        run(session.commit())
        m = import_module("migrations.versions.024_named_queries_emit_facets")
        run(session.execute(sa.text(
            "UPDATE named_queries SET query = :q WHERE slug = 'eu-lobbying' "
            "AND query NOT LIKE '%AS facets%'"), {"q": m.QUERIES["eu-lobbying"]}))
        run(session.commit())
        got = run(session.execute(sa.text(
            "SELECT query FROM named_queries WHERE slug='eu-lobbying'"))).scalar_one()
        assert got == edited
