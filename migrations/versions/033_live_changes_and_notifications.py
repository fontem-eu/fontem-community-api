"""Live changes and notifications: four new tables, nothing altered.

* live_events — the change log the live stream reads and replays from;
* live_entity_changes — the latest change per entity, for "unseen" marks;
* live_seen_marks — what each user had seen when they last opened something;
* notifications — the bell.

Each table is guarded like 030-032: a database built by create_all already
has it. Additive only, so the pods still running the previous release are
unaffected while the PreSync hook runs ahead of them.

Revision ID: 033
Revises: 032
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision: str = "033"
down_revision: Union[str, None] = "032"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TS = pg.TIMESTAMP(timezone=True)
_UUID = pg.UUID(as_uuid=False)


def _has(table: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(table)


def upgrade() -> None:
    if not _has("live_events"):
        op.create_table(
            "live_events",
            sa.Column("seq", sa.BigInteger, primary_key=True, autoincrement=True),
            sa.Column("topic_type", sa.Text, nullable=False),
            sa.Column("topic_id", sa.Text, nullable=False),
            sa.Column("entity_type", sa.Text, nullable=False),
            sa.Column("entity_id", sa.Text, nullable=False),
            sa.Column("action", sa.Text, nullable=False),
            sa.Column("part", sa.Text, nullable=True),
            sa.Column("actor_id", _UUID, nullable=True),
            sa.Column("actor_kind", sa.Text, nullable=False, server_default="user"),
            sa.Column("client_id", sa.Text, nullable=True),
            sa.Column("audience", pg.ARRAY(sa.Text), nullable=False, server_default="{}"),
            sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_live_events_created", "live_events", ["created_at"])

    if not _has("live_entity_changes"):
        op.create_table(
            "live_entity_changes",
            sa.Column("entity_type", sa.Text, nullable=False),
            sa.Column("entity_id", sa.Text, nullable=False),
            sa.Column("topic_type", sa.Text, nullable=False),
            sa.Column("topic_id", sa.Text, nullable=False),
            sa.Column("seq", sa.BigInteger, nullable=False),
            sa.Column("actor_id", _UUID, nullable=True),
            sa.Column("actor_kind", sa.Text, nullable=False, server_default="user"),
            sa.Column("audience", pg.ARRAY(sa.Text), nullable=False, server_default="{}"),
            sa.Column("changed_at", _TS, nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("entity_type", "entity_id"),
        )
        op.create_index("ix_live_entity_changes_topic", "live_entity_changes",
                        ["topic_type", "topic_id"])
        op.create_index("ix_live_entity_changes_audience", "live_entity_changes",
                        ["audience"], postgresql_using="gin")

    if not _has("live_seen_marks"):
        op.create_table(
            "live_seen_marks",
            sa.Column("user_id", _UUID, sa.ForeignKey("users.id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("entity_type", sa.Text, nullable=False),
            sa.Column("entity_id", sa.Text, nullable=False),
            sa.Column("seen_seq", sa.BigInteger, nullable=False),
            sa.Column("seen_at", _TS, nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("user_id", "entity_type", "entity_id"),
        )

    if not _has("notifications"):
        op.create_table(
            "notifications",
            sa.Column("id", _UUID, primary_key=True),
            sa.Column("user_id", _UUID, sa.ForeignKey("users.id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("kind", sa.Text, nullable=False),
            sa.Column("reason", sa.Text, nullable=False),
            sa.Column("subject_type", sa.Text, nullable=False),
            sa.Column("subject_id", sa.Text, nullable=False),
            sa.Column("object_id", sa.Text, nullable=False),
            sa.Column("actor_id", _UUID, sa.ForeignKey("users.id", ondelete="SET NULL"),
                      nullable=True),
            sa.Column("data", pg.JSONB, nullable=False, server_default="{}"),
            sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
            sa.Column("read_at", _TS, nullable=True),
            sa.UniqueConstraint("user_id", "kind", "object_id",
                                name="uq_notifications_user_object"),
        )
        op.create_index("ix_notifications_user_created", "notifications",
                        ["user_id", "created_at"])
        op.create_index("ix_notifications_unread", "notifications", ["user_id"],
                        postgresql_where=sa.text("read_at IS NULL"))
        op.create_index("ix_notifications_object", "notifications", ["object_id"])


def downgrade() -> None:
    for table in ("notifications", "live_seen_marks", "live_entity_changes", "live_events"):
        if _has(table):
            op.drop_table(table)
