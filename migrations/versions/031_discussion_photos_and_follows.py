"""Photos on discussion posts, and readers following discussions.

New tables only, each guarded like 030: a database built by create_all
already has them.

Revision ID: 031
Revises: 030
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "031"
down_revision: Union[str, None] = "030"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_UUID = sa.dialects.postgresql.UUID(as_uuid=False)
_TS = sa.dialects.postgresql.TIMESTAMP(timezone=True)
_TABLE = "discussion_photos"
_FOLLOWS = "discussion_follows"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("discussion_posts"):
        return
    if not inspector.has_table(_TABLE):
        _create_photos()
    if not inspector.has_table(_FOLLOWS):
        op.create_table(
            _FOLLOWS,
            sa.Column("discussion_id", _UUID,
                      sa.ForeignKey("discussions.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", _UUID, sa.ForeignKey("users.id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("last_seen_at", _TS, nullable=False, server_default=sa.func.now()),
            sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("discussion_id", "user_id"),
        )
        op.create_index("ix_discussion_follows_user", _FOLLOWS, ["user_id"])


def _create_photos() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("post_id", _UUID,
                  sa.ForeignKey("discussion_posts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("author_id", _UUID, sa.ForeignKey("users.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("storage_key", sa.Text, nullable=False),
        sa.Column("content_type", sa.Text, nullable=False),
        sa.Column("bytes", sa.Integer, nullable=False, server_default="0"),
        sa.Column("caption", sa.Text, nullable=False, server_default=""),
        sa.Column("status", sa.Text, nullable=False, server_default="pending"),
        sa.Column("decided_by", _UUID, sa.ForeignKey("users.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("decided_at", _TS, nullable=True),
        sa.Column("reason", sa.Text, nullable=False, server_default=""),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("status IN ('pending', 'approved', 'rejected', 'removed')",
                           name="ck_discussion_photos_status"),
    )
    op.create_index("ix_discussion_photos_post", _TABLE, ["post_id"])
    op.create_index("ix_discussion_photos_author", _TABLE, ["author_id", "created_at"])
    op.execute(f"CREATE INDEX ix_discussion_photos_pending ON {_TABLE} "
               "(created_at) WHERE status = 'pending'")


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table in (_FOLLOWS, _TABLE):
        if inspector.has_table(table):
            op.drop_table(table)
