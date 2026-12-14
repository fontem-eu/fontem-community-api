"""The European Parliament's debates as a briefing, followed by default.

Three columns the feed did not need until now:

- ``query_groups.default_volume``: a briefing everyone starts with, at this
  many items a week. New accounts are given a watch on it, and the front page
  shows it to visitors. NULL, every briefing until now, is one you choose.
- ``watches.origin``: 'default' for a watch the platform gave at sign-up,
  'reader' for one the reader asked for or has since changed. The front page
  reads it: someone holding only defaults has not chosen anything yet, and
  still sees what a visitor does.
- ``named_queries.lag_days``: how far back the runner re-reads this query,
  where the runner's own week is too short. The Parliament's API has published
  a sitting's report up to two weeks after it; with a week, a debate would be
  past the window before it could be found.

And the briefing: group ``eu-parliament`` with the query
``parliament-debates``. One item is one debate, ranked by how many people
spoke in it. Its regions are the countries of the members who did, so a
watch on Portugal is the debates Portuguese members took part in.

Seeded by slug and only where absent: an environment that already has one
keeps it.

Revision ID: 046
Revises: 045
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "046"
down_revision: Union[str, None] = "045"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

GROUP_SLUG = "eu-parliament"
QUERY_SLUG = "parliament-debates"
#: Items a week. A session week has some thirty debates; most weeks have none.
DEFAULT_VOLUME = 5
#: Two weeks for the report, two for a session that ran into a holiday, and
#: the runner's own week of slack.
LAG_DAYS = 35

# Title: "14. Political hate speech in Europe (debate)" without its number on
# the agenda and its kind. The card shows it in the reader's language, which
# is looked up when the card is (title_translations.py).
DEBATES_QUERY = """MATCH (d:Debate)<-[:MADE_IN]-(s:Speech)-[:SPOKEN_BY]->(p:Politician)
WHERE d.kind = 'PLENARY_DEBATE'
  AND d.sitting_date > left($since, 10)
  AND s.kind <> 'chair'
WITH d, count(s) AS speeches, count(DISTINCT p) AS speakers,
  collect(DISTINCT CASE p.country
    WHEN 'AUT' THEN 'AT' WHEN 'BEL' THEN 'BE' WHEN 'BGR' THEN 'BG' WHEN 'HRV' THEN 'HR'
    WHEN 'CYP' THEN 'CY' WHEN 'CZE' THEN 'CZ' WHEN 'DNK' THEN 'DK' WHEN 'EST' THEN 'EE'
    WHEN 'FIN' THEN 'FI' WHEN 'FRA' THEN 'FR' WHEN 'DEU' THEN 'DE' WHEN 'GRC' THEN 'EL'
    WHEN 'HUN' THEN 'HU' WHEN 'IRL' THEN 'IE' WHEN 'ITA' THEN 'IT' WHEN 'LVA' THEN 'LV'
    WHEN 'LTU' THEN 'LT' WHEN 'LUX' THEN 'LU' WHEN 'MLT' THEN 'MT' WHEN 'NLD' THEN 'NL'
    WHEN 'POL' THEN 'PL' WHEN 'PRT' THEN 'PT' WHEN 'ROU' THEN 'RO' WHEN 'SVK' THEN 'SK'
    WHEN 'SVN' THEN 'SI' WHEN 'ESP' THEN 'ES' WHEN 'SWE' THEN 'SE' END) AS regions
WHERE speakers >= 5
  AND ('EU' IN $nuts OR any(r IN regions WHERE any(n IN $nuts WHERE r STARTS WITH n)))
WITH d, speeches, speakers, regions, split(d.title_en, '. ') AS parts
WITH d, speeches, speakers, regions,
  CASE WHEN parts[0] =~ '[0-9.]+' THEN substring(d.title_en, size(parts[0]) + 2)
       ELSE d.title_en END AS numberless
WITH d, speeches, speakers, regions,
  replace(replace(replace(replace(numberless, ' (debate)', ''), ' (topical debate)', ''),
    ' (joint debate)', ''), ' (continuation of debate)', '') AS headline
RETURN
  d.debate_id AS item_id,
  coalesce(d.start_time, d.sitting_date) AS item_time,
  CASE WHEN size(regions) = 0 THEN ['EU'] ELSE regions END AS nuts,
  speakers AS rank_value,
  toString(speakers) + ' people spoke in the European Parliament debate: ' + headline AS title,
  'https://dargle.eu/debates/' + d.debate_id AS link,
  headline AS summary,
  {
    kind: 'debate',
    headline: headline,
    speakers: speakers,
    speeches: speeches
  } AS facets
ORDER BY item_time DESC, rank_value DESC"""


def _add_missing(table: str, column: sa.Column, check: tuple[str, str] | None = None) -> None:
    """Add ``column`` to ``table``, with its check, where it is not there yet:
    a database stamped back and upgraded again already has it."""
    if column.name in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}:
        return
    op.add_column(table, column)
    if check:
        op.create_check_constraint(check[0], table, check[1])


def upgrade() -> None:
    _add_missing(
        "query_groups", sa.Column("default_volume", sa.Integer(), nullable=True),
        ("query_groups_default_volume_range",
         "default_volume IS NULL OR default_volume BETWEEN 1 AND 200"))
    _add_missing(
        "watches", sa.Column("origin", sa.Text(), nullable=False, server_default="reader"),
        ("watches_origin_known", "origin IN ('reader', 'default')"))
    _add_missing("named_queries", sa.Column("lag_days", sa.Integer(), nullable=True))

    conn = op.get_bind()
    conn.execute(
        sa.text(
            "INSERT INTO query_groups (id, slug, name, description, sort_order, visibility,"
            " default_volume, created_at, updated_at) VALUES (gen_random_uuid(), :slug, :name,"
            " :description, 30, 'public', :volume, NOW(), NOW()) ON CONFLICT (slug) DO NOTHING"),
        {"slug": GROUP_SLUG, "name": "European Parliament debates",
         "description": ("What the European Parliament debates in plenary, word for word: "
                         "the debates most people spoke in."),
         "volume": DEFAULT_VOLUME})
    conn.execute(
        sa.text(
            "INSERT INTO named_queries (id, slug, name, description, lang, query, params, status,"
            " waivers, contract_ok, lag_days, created_at, updated_at) VALUES (gen_random_uuid(),"
            " :slug, :name, :description, 'cypher', :query, '[]'::jsonb, 'published', '{}'::jsonb,"
            " TRUE, :lag, NOW(), NOW()) ON CONFLICT (slug) DO NOTHING"),
        {"slug": QUERY_SLUG, "name": "European Parliament debates",
         "description": ("Plenary debates with at least five speakers, ranked by how many "
                         "spoke, in the countries of the members who did."),
         "query": DEBATES_QUERY, "lag": LAG_DAYS})
    conn.execute(
        sa.text(
            "INSERT INTO query_group_members (group_id, query_id, sort_order)"
            " SELECT g.id, q.id, 0 FROM query_groups g, named_queries q"
            " WHERE g.slug = :group_slug AND q.slug = :query_slug ON CONFLICT DO NOTHING"),
        {"group_slug": GROUP_SLUG, "query_slug": QUERY_SLUG})


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(sa.text("DELETE FROM query_groups WHERE slug = :slug"), {"slug": GROUP_SLUG})
    conn.execute(sa.text("DELETE FROM named_queries WHERE slug = :slug"), {"slug": QUERY_SLUG})
    op.drop_column("named_queries", "lag_days")
    op.drop_constraint("watches_origin_known", "watches", type_="check")
    op.drop_column("watches", "origin")
    op.drop_constraint("query_groups_default_volume_range", "query_groups", type_="check")
    op.drop_column("query_groups", "default_volume")
