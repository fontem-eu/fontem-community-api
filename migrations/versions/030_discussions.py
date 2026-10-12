"""Discussions: threads on an entity, their posts, voices and reader reports.

New tables only, so the running code never sees a shape it does not know.
Each table is guarded on its own: a database built by create_all (the
integration tests, a hand-built environment) already has them.

Revision ID: 030
Revises: 029
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "030"
down_revision: Union[str, None] = "029"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_UUID = sa.dialects.postgresql.UUID(as_uuid=False)
_TS = sa.dialects.postgresql.TIMESTAMP(timezone=True)
_JSONB = sa.dialects.postgresql.JSONB

_STATUS = "status IN ('pending', 'published', 'held', 'blocked', 'removed')"


def _has(bind, table: str) -> bool:
    return sa.inspect(bind).has_table(table)


def _user(column: str, *, nullable: bool = False, ondelete: str = "CASCADE") -> sa.Column:
    return sa.Column(column, _UUID, sa.ForeignKey("users.id", ondelete=ondelete),
                     nullable=nullable)


def _created() -> sa.Column:
    return sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now())


def upgrade() -> None:
    bind = op.get_bind()
    if not _has(bind, "users"):
        return
    if not _has(bind, "discussions"):
        _create_discussions()
    if not _has(bind, "discussion_posts"):
        _create_posts()
    if not _has(bind, "discussion_voices"):
        op.create_table(
            "discussion_voices",
            sa.Column("discussion_id", _UUID,
                      sa.ForeignKey("discussions.id", ondelete="CASCADE"), nullable=False),
            _user("user_id"),
            _created(),
            sa.PrimaryKeyConstraint("discussion_id", "user_id"),
        )
    if not _has(bind, "discussion_reports"):
        op.create_table(
            "discussion_reports",
            sa.Column("post_id", _UUID,
                      sa.ForeignKey("discussion_posts.id", ondelete="CASCADE"),
                      nullable=False),
            _user("user_id"),
            sa.Column("reason", sa.Text, nullable=False, server_default="other"),
            sa.Column("details", sa.Text, nullable=False, server_default=""),
            sa.Column("resolved_at", _TS, nullable=True),
            _created(),
            sa.PrimaryKeyConstraint("post_id", "user_id"),
        )


def _create_discussions() -> None:
    op.create_table(
        "discussions",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("entity_type", sa.Text, nullable=False),
        sa.Column("entity_id", sa.Text, nullable=False),
        sa.Column("entity_label", sa.Text, nullable=False, server_default=""),
        sa.Column("title", sa.Text, nullable=False),
        _user("author_id"),
        sa.Column("status", sa.Text, nullable=False, server_default="pending"),
        sa.Column("last_activity_at", _TS, nullable=False, server_default=sa.func.now()),
        _created(),
        sa.CheckConstraint(
            "entity_type IN ('story', 'company', 'authority', 'lobbyist', 'contract', 'grant')",
            name="ck_discussions_entity_type"),
        sa.CheckConstraint(_STATUS, name="ck_discussions_status"),
    )
    op.execute("CREATE INDEX ix_discussions_entity ON discussions "
               "(entity_type, entity_id, status, last_activity_at DESC)")
    op.execute("CREATE INDEX ix_discussions_recent ON discussions "
               "(status, last_activity_at DESC)")
    op.create_index("ix_discussions_author", "discussions", ["author_id"])


def _create_posts() -> None:
    op.create_table(
        "discussion_posts",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("discussion_id", _UUID,
                  sa.ForeignKey("discussions.id", ondelete="CASCADE"), nullable=False),
        _user("author_id"),
        sa.Column("body_md", sa.Text, nullable=False, server_default=""),
        sa.Column("is_opening", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("reply_to", _UUID,
                  sa.ForeignKey("discussion_posts.id", ondelete="CASCADE"), nullable=True),
        sa.Column("status", sa.Text, nullable=False, server_default="pending"),
        sa.Column("moderation", _JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("next_attempt_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.Column("blocked_at", _TS, nullable=True),
        _user("decided_by", nullable=True, ondelete="SET NULL"),
        sa.Column("appeal", sa.Text, nullable=True),
        sa.Column("appealed_at", _TS, nullable=True),
        _created(),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(_STATUS, name="ck_discussion_posts_status"),
    )
    op.create_index("ix_discussion_posts_thread", "discussion_posts",
                    ["discussion_id", "created_at"])
    op.create_index("ix_discussion_posts_author", "discussion_posts",
                    ["author_id", "created_at"])
    op.execute("CREATE INDEX ix_discussion_posts_pending ON discussion_posts "
               "(next_attempt_at) WHERE status = 'pending'")
    op.execute("CREATE INDEX ix_discussion_posts_held ON discussion_posts "
               "(created_at) WHERE status = 'held'")


def downgrade() -> None:
    bind = op.get_bind()
    for table in ("discussion_reports", "discussion_voices", "discussion_posts", "discussions"):
        if _has(bind, table):
            op.drop_table(table)
