"""Achievements and guided tours: two new tables, and badges for what people
have already done.

* user_achievements — the badges a user has earned (src/domain/achievement.py);
* user_tours — the guided tours they have finished or skipped.

The backfill gives existing users the badges their history already earns,
from the tables that record it, dated by the first time they did it. No
notifications: a bell full of old news on the first visit after the release
helps nobody. The two badges only the browser sees — a search, a look at
the Atlas — have no history to read and start empty for everyone.

Guarded like 030-033, so a database built by create_all is left alone, and
each backfill source is skipped when its table is missing. Additive only.

Revision ID: 034
Revises: 033
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision: str = "034"
down_revision: Union[str, None] = "033"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TS = pg.TIMESTAMP(timezone=True)
_UUID = pg.UUID(as_uuid=False)

#: code → (tables it reads, rows of (uid, at, ref) — one per qualifying act).
_BACKFILL = {
    "first_story": (
        ("reports",),
        "SELECT created_by AS uid, created_at AS at, id::text AS ref FROM reports",
    ),
    "published_story": (
        ("reports",),
        "SELECT created_by AS uid, created_at AS at, id::text AS ref FROM reports "
        "WHERE visibility IN ('public_auth', 'public_open')",
    ),
    "first_post": (
        ("discussion_posts",),
        "SELECT author_id AS uid, created_at AS at, id::text AS ref FROM discussion_posts "
        "WHERE status = 'published'",
    ),
    "asked_assistant": (
        ("assist_messages",),
        "SELECT user_id AS uid, created_at AS at, NULL::text AS ref FROM assist_messages "
        "WHERE role = 'user'",
    ),
    "followed_tag": (
        ("user_followed_tags",),
        "SELECT user_id AS uid, followed_at AS at, tag AS ref FROM user_followed_tags",
    ),
    "briefing_watch": (
        ("watches",),
        "SELECT user_id AS uid, created_at AS at, NULL::text AS ref FROM watches",
    ),
    "studio_query": (
        ("data_queries", "data_projects"),
        "SELECT p.created_by AS uid, q.created_at AS at, p.id::text AS ref "
        "FROM data_queries q JOIN data_projects p ON p.id = q.project_id",
    ),
    "studio_chart": (
        ("data_plots", "data_projects"),
        "SELECT p.created_by AS uid, c.created_at AS at, p.id::text AS ref "
        "FROM data_plots c JOIN data_projects p ON p.id = c.project_id",
    ),
    "profile_complete": (
        ("user_profiles",),
        "SELECT user_id AS uid, updated_at AS at, NULL::text AS ref FROM user_profiles "
        "WHERE summary <> ''",
    ),
    "flower_received": (
        ("flowers_given", "reports"),
        "SELECT r.created_by AS uid, f.created_at AS at, r.id::text AS ref "
        "FROM flowers_given f JOIN reports r ON r.id = f.report_id "
        "WHERE f.user_id <> r.created_by",
    ),
}


def _has(table: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(table)


def upgrade() -> None:
    if not _has("user_achievements"):
        op.create_table(
            "user_achievements",
            sa.Column("user_id", _UUID, sa.ForeignKey("users.id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("code", sa.Text, nullable=False),
            sa.Column("awarded_at", _TS, nullable=False, server_default=sa.func.now()),
            sa.Column("ref", sa.Text, nullable=True),
            sa.PrimaryKeyConstraint("user_id", "code"),
        )

    if not _has("user_tours"):
        op.create_table(
            "user_tours",
            sa.Column("user_id", _UUID, sa.ForeignKey("users.id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("tour", sa.Text, nullable=False),
            sa.Column("status", sa.Text, nullable=False),
            sa.Column("updated_at", _TS, nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("user_id", "tour"),
        )

    for code, (tables, source) in _BACKFILL.items():
        if not all(_has(t) for t in tables):
            continue
        # Joined to users so a row left by a deleted account (assist_messages
        # has no foreign key) cannot break the insert.
        op.execute(sa.text(
            "INSERT INTO user_achievements (user_id, code, awarded_at, ref) "
            "SELECT u.id, :code, min(s.at), (array_agg(s.ref ORDER BY s.at))[1] "
            f"FROM ({source}) s JOIN users u ON u.id::text = s.uid::text "
            "GROUP BY u.id "
            "ON CONFLICT (user_id, code) DO NOTHING"
        ).bindparams(code=code))


def downgrade() -> None:
    for table in ("user_tours", "user_achievements"):
        if _has(table):
            op.drop_table(table)
