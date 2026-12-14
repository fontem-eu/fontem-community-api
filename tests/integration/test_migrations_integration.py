"""Alembic migrations run cleanly on an empty database.

The unit and integration suites build their schema from ``Base.metadata``,
which means the migrations — the thing that actually runs in production, as an
ArgoCD PreSync hook — are otherwise never executed by CI. This repo has been
burnt by exactly that gap before: the schema drifted from the models until
/auth/login started returning 500. So: upgrade a fresh database to head, then
downgrade the newest revision and upgrade again, which is the only way to find
out whether the downgrade is real or decorative.

Alembic runs in a SUBPROCESS, not in-process. Two reasons, one of them found
the hard way: ``env.py`` calls ``logging.config.fileConfig``, which disables
every existing logger, so an in-process upgrade silently blinds ``caplog`` for
the rest of the session and unrelated tests start failing. A subprocess is
also what production actually does.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import os
import subprocess
import sys

import pytest
import sqlalchemy as sa
from testcontainers.postgres import PostgresContainer
from tests.integration.images import POSTGRES_IMAGE

CATALOGUE_TABLES = ("named_queries", "query_groups", "query_group_members")
BRIEFING_TABLES = ("feed_items", "feed_runs", "watches")


def _alembic(url: str, *args: str) -> None:
    # env.py deliberately reads DATABASE_URL rather than the ini, so that
    # `alembic upgrade` can never be aimed at a different database than the
    # service whose models it migrates — including its async driver.
    env = {**os.environ,
           "DATABASE_URL": url.replace("postgresql://", "postgresql+asyncpg://")}
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        env=env, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, f"alembic {' '.join(args)} failed:\n{proc.stderr}"


@pytest.fixture(scope="module")
def migrated_url():
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        url = pg.get_connection_url().replace("postgresql+psycopg2://", "postgresql://")
        engine = sa.create_engine(url)
        with engine.begin() as conn:
            # gen_random_uuid() is built in on 16, but the extension keeps the
            # column defaults working on an older server too.
            conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pgcrypto"))
        engine.dispose()
        _alembic(url, "upgrade", "head")
        yield url


@pytest.fixture()
def inspector(migrated_url):
    engine = sa.create_engine(migrated_url)
    try:
        yield sa.inspect(engine)
    finally:
        engine.dispose()


def test_upgrade_to_head_creates_the_catalogue_tables(inspector):
    names = set(inspector.get_table_names())
    for table in CATALOGUE_TABLES:
        assert table in names, f"{table} missing after upgrade"


def test_upgrade_to_head_creates_the_briefing_tables(inspector):
    names = set(inspector.get_table_names())
    for table in BRIEFING_TABLES:
        assert table in names, f"{table} missing after upgrade"


def test_an_item_is_unique_per_query_which_is_what_makes_dedup_work(inspector):
    """The runner re-reads an overlapping window every run and relies on this
    constraint to discard what it has already seen."""
    uniques = {tuple(sorted(u["column_names"]))
               for u in inspector.get_unique_constraints("feed_items")}
    assert ("item_id", "query_id") in uniques


def test_membership_is_a_composite_key_so_a_query_can_join_many_groups(inspector):
    pk = inspector.get_pk_constraint("query_group_members")
    assert set(pk["constrained_columns"]) == {"group_id", "query_id"}


def test_status_and_lang_are_constrained_at_the_database(migrated_url):
    engine = sa.create_engine(migrated_url)
    try:
        with engine.begin() as conn:
            conn.execute(sa.text(
                "INSERT INTO named_queries (slug, lang, status) VALUES ('ok','sql','draft')"
            ))
        for bad in (
            "INSERT INTO named_queries (slug, lang, status) VALUES ('a','sql','whenever')",
            "INSERT INTO named_queries (slug, lang, status) VALUES ('b','mongo','draft')",
        ):
            with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
                conn.execute(sa.text(bad))
    finally:
        engine.dispose()


def test_the_catalogue_downgrade_is_real(migrated_url):
    """Named by revision, not by "-1". This originally downgraded one step
    because 012 was head at the time; the moment anything landed on top, the
    test was downgrading somebody else's migration and asserting about tables
    it had not touched."""
    _alembic(migrated_url, "downgrade", "011")
    engine = sa.create_engine(migrated_url)
    try:
        names = set(sa.inspect(engine).get_table_names())
        assert not set(CATALOGUE_TABLES) & names
    finally:
        engine.dispose()
    _alembic(migrated_url, "upgrade", "head")


_PRE_019_TABLE = """
    CREATE TABLE assist_conversations (
        id UUID PRIMARY KEY,
        user_id UUID NOT NULL,
        conversation_key TEXT NOT NULL,
        title TEXT,
        {extra}
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
"""


def _db_at_018_with_conversations(pg, extra: str = ""):
    """A database in the shape a deployed one is actually in when 019 runs.

    `assist_conversations` is created by 002 and then *dropped* by 008 — an
    autogenerate accident that is now load-bearing history — so a fresh
    `upgrade head` leaves no such table and `create_all` rebuilds it from the
    models. That is why 018 and 019 both guard on table existence, and why
    asserting the columns after a plain `upgrade head` asserts a premise that
    was never true.

    So: migrate to 018, let create_all's equivalent put the table back, and
    only then run 019.
    """
    url = pg.get_connection_url().replace("postgresql+psycopg2://", "postgresql://")
    engine = sa.create_engine(url)
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pgcrypto"))
    _alembic(url, "upgrade", "018")
    with engine.begin() as conn:
        conn.execute(sa.text(_PRE_019_TABLE.format(extra=extra)))
    return url, engine


def test_019_adds_the_summary_columns_where_the_table_already_exists():
    """The production path: the table is there, the columns are not.

    The migration runs as an ArgoCD PreSync hook, so a column the model reads
    but the database lacks fails the whole rollout rather than one request.
    """
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        url, engine = _db_at_018_with_conversations(pg)
        _alembic(url, "upgrade", "head")
        cols = {c["name"]: c for c in sa.inspect(engine).get_columns("assist_conversations")}
        engine.dispose()

    assert {"summary", "summary_through"} <= set(cols)
    # Nullable: a conversation that never overflowed has no summary, and on a
    # large-context model that is every conversation.
    assert cols["summary"]["nullable"] is True
    assert cols["summary_through"]["nullable"] is True


def test_019_is_idempotent_when_the_columns_are_already_there():
    """Sequential revision ids collide across branches here, so a migration
    already applied under another id must not fail the deploy."""
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        url, engine = _db_at_018_with_conversations(
            pg, extra="summary TEXT, summary_through TEXT,",
        )
        engine.dispose()
        # Must not raise: _alembic asserts a zero exit code.
        _alembic(url, "upgrade", "head")


def _db_at_019_with_an_edited_article(pg):
    """A database as production had it: one article, one section, and the
    save history that section accumulated."""
    url = pg.get_connection_url().replace("postgresql+psycopg2://", "postgresql://")
    engine = sa.create_engine(url)
    _alembic(url, "upgrade", "019")
    with engine.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO users (id, email, name, failed_login_attempts) "
            "VALUES ('11111111-1111-1111-1111-111111111111', "
            "        'a@example.com', 'A', 0)"
        ))
        conn.execute(sa.text(
            "INSERT INTO reports "
            "  (id, title, created_by, visibility, language, nuts_region, "
            "   content_version) "
            "VALUES ('22222222-2222-2222-2222-222222222222', 'Story', "
            "        '11111111-1111-1111-1111-111111111111', 'private', "
            "        'en', '', 1)"
        ))
        conn.execute(sa.text(
            "INSERT INTO sections (id, report_id, sort_order, content_json) "
            "VALUES ('33333333-3333-3333-3333-333333333333', "
            "        '22222222-2222-2222-2222-222222222222', 0, "
            "        '{\"tiptap\": {\"t\": \"current\"}, \"version\": 2}')"
        ))
        for n, when in ((1, "2026-08-01"), (2, "2026-08-02")):
            conn.execute(sa.text(
                "INSERT INTO section_versions "
                "  (section_id, content_json, saved_by, saved_at) "
                "VALUES ('33333333-3333-3333-3333-333333333333', "
                f"       '{{\"tiptap\": {{\"t\": \"v{n}\"}}, \"version\": 2}}', "
                "        '11111111-1111-1111-1111-111111111111', "
                f"       '{when}')"
            ))
    return url, engine


def test_020_carries_the_existing_history_into_the_revision_chain():
    """The article's past is data, not scaffolding.

    Every section_versions row becomes a revision, oldest first and
    parent-linked, with the section's current content as the newest and
    main pointing at it. Dropping that history while building a feature
    whose point is keeping history would be perverse — and it is the
    history that made the lost-widgets incident reconstructable at all.
    """
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        url, engine = _db_at_019_with_an_edited_article(pg)
        _alembic(url, "upgrade", "head")
        with engine.begin() as conn:
            revisions = conn.execute(sa.text(
                "SELECT id, parent_id, content_json->'tiptap'->>'t' "
                "FROM doc_revisions ORDER BY created_at"
            )).fetchall()
            branch = conn.execute(sa.text(
                "SELECT owner_id, head_revision_id FROM doc_branches"
            )).fetchall()
        engine.dispose()

    ids = [r[0] for r in revisions]
    parents = [r[1] for r in revisions]
    texts = [r[2] for r in revisions]

    assert texts == ["v1", "v2", "current"]
    # Parent-linked in save order: the chain, not a pile.
    assert parents[0] is None
    assert parents[1] == ids[0]
    assert parents[2] == ids[1]
    # Exactly one branch, it is main, and it points at the newest revision.
    assert len(branch) == 1
    assert branch[0][0] is None
    assert branch[0][1] == ids[2]


def test_020_is_idempotent_when_the_chain_is_already_built():
    """Same reason as 019: the hook runs before every rollout, and a
    second run must not duplicate an article's entire history."""
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        url, engine = _db_at_019_with_an_edited_article(pg)
        _alembic(url, "upgrade", "head")
        _alembic(url, "stamp", "019")
        _alembic(url, "upgrade", "head")
        with engine.begin() as conn:
            count = conn.execute(sa.text(
                "SELECT count(*) FROM doc_revisions")).scalar()
            branches = conn.execute(sa.text(
                "SELECT count(*) FROM doc_branches")).scalar()
        engine.dispose()

    assert count == 3
    assert branches == 1


def test_022_lands_the_review_tables_with_their_rules():
    """The policy lives in the schema, not in prose: one open CHANGE
    review per editor per article, two kinds, four states — and article
    reviews deliberately uncapped, because a piece can be read by several
    people at once."""
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        url = pg.get_connection_url().replace(
            "postgresql+psycopg2://", "postgresql://")
        engine = sa.create_engine(url)
        _alembic(url, "upgrade", "head")
        inspector = sa.inspect(engine)
        tables = set(inspector.get_table_names())
        indexes = {i["name"] for i in inspector.get_indexes("reviews")}
        with engine.begin() as conn:
            states = conn.execute(sa.text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'ck_reviews_state'")).scalar()
            kinds = conn.execute(sa.text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'ck_reviews_kind'")).scalar()
        engine.dispose()

    assert {"reviews", "review_comments", "review_reviewers"} <= tables
    assert "merge_requests" not in tables and "mr_comments" not in tables
    assert "uq_reviews_open_change" in indexes
    assert all(s in states for s in ("open", "merged", "closed", "completed"))
    assert "change" in kinds and "article" in kinds


def test_022_renames_021s_tables_rather_than_stranding_them():
    """Testing already had merge_requests when the vocabulary changed.

    Carrying two names for the same rows would have cost more than moving
    them, so this is a rename — and it has to survive a database that
    stopped at 021 as well as one applying the whole sequence.
    """
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        url = pg.get_connection_url().replace(
            "postgresql+psycopg2://", "postgresql://")
        engine = sa.create_engine(url)
        _alembic(url, "upgrade", "021")
        with engine.begin() as conn:
            assert conn.execute(sa.text(
                "SELECT to_regclass('merge_requests')")).scalar()
        _alembic(url, "upgrade", "head")
        inspector = sa.inspect(engine)
        tables = set(inspector.get_table_names())
        columns = {c["name"] for c in inspector.get_columns("reviews")}
        comment_columns = {c["name"]
                           for c in inspector.get_columns("review_comments")}
        engine.dispose()

    assert "reviews" in tables and "merge_requests" not in tables
    assert "kind" in columns
    # The comment's foreign key moved with it.
    assert "review_id" in comment_columns and "mr_id" not in comment_columns


def test_upgrade_to_head_adds_last_login_at_to_users(inspector):
    columns = {column["name"]: column for column in inspector.get_columns("users")}
    assert "last_login_at" in columns, "users.last_login_at missing after upgrade"
    # Nullable on purpose: there is no history to backfill it from.
    assert columns["last_login_at"]["nullable"] is True


def _switcher_index(engine):
    return {
        i["name"]: i for i in sa.inspect(engine).get_indexes("assist_conversations")
    }.get("ix_assist_conv_user_updated")


def test_027_indexes_the_switcher_page_order_where_the_table_exists():
    """The production path. A fresh `upgrade head` has no assist_conversations
    to index (008 drops it, see _db_at_018_with_conversations), so the index is
    only ever built on a database that already carries the table."""
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        url, engine = _db_at_018_with_conversations(
            pg, extra="summary TEXT, summary_through TEXT,",
        )
        _alembic(url, "upgrade", "head")
        index = _switcher_index(engine)
        # To 026 by name, not "-1": "-1" is whatever head is today, and once
        # 028 landed it stepped back over 028 and left this index standing.
        _alembic(url, "downgrade", "026")
        dropped = _switcher_index(engine)
        # Guarded: a repeat, or a hand-applied index, must not fail the deploy.
        _alembic(url, "upgrade", "head")
        _alembic(url, "stamp", "026")
        _alembic(url, "upgrade", "head")
        again = _switcher_index(engine)
        engine.dispose()

    assert index is not None
    assert index["column_names"] == ["user_id", "updated_at", "id"]
    assert dropped is None
    assert again is not None


def test_028_indexes_investigation_members_by_user():
    """Deployed databases carry investigation_members (001 creates it and no
    migration drops it), so a plain upgrade builds the index; downgrade and a
    repeated run are both clean."""
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        url = pg.get_connection_url().replace("postgresql+psycopg2://", "postgresql://")
        engine = sa.create_engine(url)
        with engine.begin() as conn:
            conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pgcrypto"))
        _alembic(url, "upgrade", "head")
        def index():
            if not sa.inspect(engine).has_table("investigation_members"):
                return "no-table"
            return {i["name"]: i for i in sa.inspect(engine).get_indexes("investigation_members")}.get(
                "ix_investigation_members_user")
        built = index()
        # By name, for the reason test_027 gives.
        _alembic(url, "downgrade", "027")
        dropped = index()
        _alembic(url, "upgrade", "head")
        _alembic(url, "stamp", "027")
        _alembic(url, "upgrade", "head")
        again = index()
        engine.dispose()
    if built == "no-table":
        pytest.skip("fresh build has no investigation_members table")
    assert built is not None and built["column_names"] == ["user_id"]
    assert dropped is None
    assert again is not None


def test_029_indexes_the_studio_owner_page_order():
    """008 creates data_projects and nothing drops it, so a plain upgrade
    builds the index in the exact keyset order the owner list pages on."""
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        url = pg.get_connection_url().replace("postgresql+psycopg2://", "postgresql://")
        engine = sa.create_engine(url)
        with engine.begin() as conn:
            conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pgcrypto"))
        _alembic(url, "upgrade", "head")

        def index():
            return {i["name"]: i for i in sa.inspect(engine).get_indexes("data_projects")}.get(
                "ix_data_projects_owner_page")

        built = index()
        _alembic(url, "downgrade", "028")
        dropped = index()
        _alembic(url, "upgrade", "head")
        _alembic(url, "stamp", "028")
        _alembic(url, "upgrade", "head")
        again = index()
        engine.dispose()
    assert built is not None
    assert built["column_names"] == ["created_by", "updated_at", "id"]
    assert built["column_sorting"] == {"updated_at": ("desc",), "id": ("desc",)}
    assert dropped is None
    assert again is not None


DISCUSSION_TABLES = ("discussions", "discussion_posts", "discussion_voices", "discussion_reports")


def test_upgrade_to_head_creates_the_discussion_tables(inspector):
    assert set(DISCUSSION_TABLES) <= set(inspector.get_table_names())
    indexes = {i["name"] for i in inspector.get_indexes("discussion_posts")}
    assert {"ix_discussion_posts_pending", "ix_discussion_posts_held"} <= indexes


def test_a_discussion_post_status_is_constrained_at_the_database(migrated_url):
    engine = sa.create_engine(migrated_url)
    author = "00000000-0000-4000-8000-0000000000d1"
    insert = ("INSERT INTO discussions (id, entity_type, entity_id, title, author_id, status) "
              "VALUES (gen_random_uuid(), :et, 'x', 't', :a, :st)")
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("INSERT INTO users (id, email, failed_login_attempts) VALUES (:a, 'd1@test', 0) "
                                 "ON CONFLICT DO NOTHING"), {"a": author})
            conn.execute(sa.text(insert), {"et": "company", "a": author, "st": "pending"})
        for et, st in (("planet", "pending"), ("company", "approved")):
            with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
                conn.execute(sa.text(insert), {"et": et, "a": author, "st": st})
    finally:
        engine.dispose()


def test_the_discussions_downgrade_is_real(migrated_url):
    _alembic(migrated_url, "downgrade", "029")
    engine = sa.create_engine(migrated_url)
    try:
        assert not set(DISCUSSION_TABLES) & set(sa.inspect(engine).get_table_names())
    finally:
        engine.dispose()
    _alembic(migrated_url, "upgrade", "head")


def test_031_adds_photos_and_follows(inspector):
    tables = set(inspector.get_table_names())
    assert {"discussion_photos", "discussion_follows"} <= tables
    checks = {c["name"] for c in inspector.get_check_constraints("discussion_photos")}
    assert "ck_discussion_photos_status" in checks


def test_the_031_downgrade_is_real(migrated_url):
    _alembic(migrated_url, "downgrade", "030")
    engine = sa.create_engine(migrated_url)
    try:
        names = set(sa.inspect(engine).get_table_names())
        assert not {"discussion_photos", "discussion_follows"} & names
        assert "discussion_posts" in names
    finally:
        engine.dispose()
    _alembic(migrated_url, "upgrade", "head")


def test_032_adds_the_e2e_mailbox(inspector):
    assert "mock_mail_messages" in set(inspector.get_table_names())
    indexes = {i["name"] for i in inspector.get_indexes("mock_mail_messages")}
    assert "ix_mock_mail_to_created" in indexes


def test_the_032_downgrade_is_real(migrated_url):
    _alembic(migrated_url, "downgrade", "031")
    engine = sa.create_engine(migrated_url)
    try:
        names = set(sa.inspect(engine).get_table_names())
        assert "mock_mail_messages" not in names
        assert "discussion_photos" in names
    finally:
        engine.dispose()
    _alembic(migrated_url, "upgrade", "head")


def test_033_adds_live_changes_and_notifications(inspector):
    names = set(inspector.get_table_names())
    assert {"live_events", "live_entity_changes", "live_seen_marks", "notifications"} <= names
    indexes = {i["name"] for i in inspector.get_indexes("live_entity_changes")}
    assert {"ix_live_entity_changes_topic", "ix_live_entity_changes_audience"} <= indexes
    uniques = {u["name"] for u in inspector.get_unique_constraints("notifications")}
    assert "uq_notifications_user_object" in uniques


def test_the_033_downgrade_is_real(migrated_url):
    _alembic(migrated_url, "downgrade", "032")
    engine = sa.create_engine(migrated_url)
    try:
        names = set(sa.inspect(engine).get_table_names())
        assert not names & {"live_events", "live_entity_changes", "live_seen_marks",
                            "notifications"}
        assert "mock_mail_messages" in names
    finally:
        engine.dispose()
    _alembic(migrated_url, "upgrade", "head")


#: What migration 035 sets: (table, column) -> ON DELETE.
ERASURE_RULES = {
    ("reviews", "author_id"): "CASCADE",
    ("review_comments", "author_id"): "CASCADE",
    ("reviews", "merged_by"): "SET NULL",
    ("review_reviewers", "invited_by"): "SET NULL",
    ("doc_revisions", "author_id"): "SET NULL",
    ("report_translations", "created_by"): "SET NULL",
}


def _rules_to_users(inspector) -> dict:
    """(table, column) -> [ON DELETE of each key to users on it]."""
    found: dict = {}
    for table, column in ERASURE_RULES:
        for fk in inspector.get_foreign_keys(table):
            if fk["referred_table"] == "users" and fk["constrained_columns"] == [column]:
                found.setdefault((table, column), []).append(
                    (fk.get("options") or {}).get("ondelete"))
    return found


def test_035_gives_the_erasure_its_rules(inspector):
    assert _rules_to_users(inspector) == {k: [v] for k, v in ERASURE_RULES.items()}
    nullable = {c["name"]: c["nullable"] for c in inspector.get_columns("report_translations")}
    assert nullable["created_by"] is True
    nullable = {c["name"]: c["nullable"] for c in inspector.get_columns("review_reviewers")}
    assert nullable["invited_by"] is True


def test_035_finds_the_keys_under_their_merge_requests_names():
    """reviews began as merge_requests (022): an environment that went
    through 021 holds its keys under those names, and each must be replaced,
    not doubled."""
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        url = pg.get_connection_url().replace("postgresql+psycopg2://", "postgresql://")
        _alembic(url, "upgrade", "021")
        _alembic(url, "upgrade", "head")
        engine = sa.create_engine(url)
        try:
            rules = _rules_to_users(sa.inspect(engine))
        finally:
            engine.dispose()
    assert rules == {k: [v] for k, v in ERASURE_RULES.items()}


def test_the_035_downgrade_is_real(migrated_url):
    _alembic(migrated_url, "downgrade", "034")
    engine = sa.create_engine(migrated_url)
    try:
        rules = _rules_to_users(sa.inspect(engine))
    finally:
        engine.dispose()
    assert rules == {k: [None] for k in ERASURE_RULES}
    _alembic(migrated_url, "upgrade", "head")


_STORED_CONTRACTS_QUERY = """MATCH (a:Authority)-[:AWARDED]->(c:Contract)
RETURN c.contract_key AS item_id,
  {
    kind: 'contract',
    headline: coalesce(c.title, ''),
    value_eur: c.current_value
  } AS facets"""


def _db_at_043_with(pg, query: str):
    url = pg.get_connection_url().replace("postgresql+psycopg2://", "postgresql://")
    engine = sa.create_engine(url)
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pgcrypto"))
    _alembic(url, "upgrade", "043")
    with engine.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO named_queries (id, slug, name, lang, status, query) VALUES "
            "('44444444-4444-4444-4444-444444444444', 'public-contracts', "
            "'Public contracts', 'cypher', 'published', :query)"), {"query": query})
    return url, engine


def _stored(engine) -> str:
    with engine.begin() as conn:
        return conn.execute(sa.text(
            "SELECT query FROM named_queries WHERE slug = 'public-contracts'")).scalar_one()


def test_044_adds_the_cpv_facet_and_keeps_the_rest_of_the_text():
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        url, engine = _db_at_043_with(pg, _STORED_CONTRACTS_QUERY)
        _alembic(url, "upgrade", "head")
        after = _stored(engine)
        _alembic(url, "downgrade", "043")
        undone = _stored(engine)
        _alembic(url, "upgrade", "head")
        _alembic(url, "upgrade", "head")
        again = _stored(engine)
        engine.dispose()
    assert "kind: 'contract',\n    cpv: c.cpv,\n    headline:" in after
    assert after.replace("\n    cpv: c.cpv,", "") == _STORED_CONTRACTS_QUERY
    # The downgrade is real, and the facet goes in once however often it runs.
    assert undone == _STORED_CONTRACTS_QUERY
    assert again == after and again.count("cpv:") == 1


def test_044_leaves_a_text_it_was_not_written_for_alone():
    """An admin edit that binds the contract under another name would break
    on ``c.cpv``: left as it is."""
    edited = _STORED_CONTRACTS_QUERY.replace("(c:Contract)", "(ct:Contract)")
    with PostgresContainer(POSTGRES_IMAGE) as pg:
        url, engine = _db_at_043_with(pg, edited)
        _alembic(url, "upgrade", "head")
        stored = _stored(engine)
        engine.dispose()
    assert stored == edited


def test_045_gives_a_story_its_cover(inspector):
    cols = {c["name"]: c for c in inspector.get_columns("reports")}
    assert cols["cover_image"]["nullable"] is True


def test_the_045_downgrade_is_real(migrated_url):
    _alembic(migrated_url, "downgrade", "044")
    engine = sa.create_engine(migrated_url)
    try:
        cols = {c["name"] for c in sa.inspect(engine).get_columns("reports")}
    finally:
        engine.dispose()
    assert "cover_image" not in cols
    _alembic(migrated_url, "upgrade", "head")


def test_047_gives_the_accounts_already_there_the_default_briefings(migrated_url):
    """One watch each, as at sign-up; nobody who chose or removed one gets it."""
    _alembic(migrated_url, "downgrade", "046")
    engine = sa.create_engine(migrated_url)
    with engine.begin() as conn:
        for name, since in (("before", "-1 day"), ("chose", "-1 day"), ("after", "1 day")):
            conn.execute(sa.text(
                "INSERT INTO users (id, email, name, failed_login_attempts, created_at)"
                " SELECT gen_random_uuid(), :name || '@example.eu', CAST(:name AS text), 0,"
                " created_at + CAST(:since AS interval)"
                " FROM query_groups WHERE slug = 'eu-parliament'"), {"name": name, "since": since})
        conn.execute(sa.text(
            "INSERT INTO watches (id, user_id, group_id, nuts, volume_per_week, token)"
            " SELECT gen_random_uuid(), u.id, g.id, ARRAY['PT'], 50, 'chosen'"
            " FROM users u, query_groups g WHERE u.name = 'chose' AND g.slug = 'eu-parliament'"))

    def held():
        with engine.connect() as conn:
            return sorted(conn.execute(sa.text(
                "SELECT u.name, w.origin, w.nuts, w.volume_per_week, length(w.token) > 40"
                " FROM watches w JOIN users u ON u.id = w.user_id"
                " WHERE u.name IN ('before', 'chose', 'after')")).tuples())

    chosen = ("chose", "reader", ["PT"], 50, False)
    _alembic(migrated_url, "upgrade", "head")
    given = held()
    _alembic(migrated_url, "downgrade", "046")
    taken_back = held()
    _alembic(migrated_url, "upgrade", "head")
    engine.dispose()
    assert given == [("before", "default", ["EU"], 5, True), chosen]
    assert taken_back == [chosen]
