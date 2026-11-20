"""Assistant turns that outlive the request that started them.

A signed-in turn used to run inside its HTTP response, so it died with the
connection: on a phone, switching apps for a moment cancelled the turn, and
since its rows were committed only at the end, nothing of it was kept. A turn
now runs on its own (src/assistant/turns.py) and writes what it streams to
`assist_turn_events`, so the panel can reconnect and read on from where it was.

`assist_turns` is one row per turn, with its state and a heartbeat that says
the pod running it is still alive. At most one turn per conversation runs at a
time (the partial unique index). Events are kept for a day after the turn ends.

Revision ID: 043
Revises: 042
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision: str = "043"
down_revision: Union[str, None] = "042"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Guarded like 041: revision ids collide across branches, and a replay over
    # tables that are already there must not fail the deploy.
    if sa.inspect(op.get_bind()).has_table("assist_turns"):
        return
    op.create_table(
        "assist_turns",
        sa.Column("id", UUID(as_uuid=False), primary_key=True),
        # Deleting an account deletes its turns and, through them, their events.
        sa.Column("user_id", UUID(as_uuid=False),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("conversation_key", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="running"),
        sa.Column("stop_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("last_seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("started_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("heartbeat_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("finished_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('running', 'done', 'stopped', 'interrupted')",
            name="ck_assist_turns_status"),
    )
    op.create_index(
        "uq_assist_turns_one_running", "assist_turns", ["user_id", "conversation_key"],
        unique=True, postgresql_where=sa.text("status = 'running'"))
    op.create_index("ix_assist_turns_finished", "assist_turns", ["finished_at"])
    op.create_table(
        "assist_turn_events",
        sa.Column("turn_id", UUID(as_uuid=False),
                  sa.ForeignKey("assist_turns.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("seq", sa.Integer(), primary_key=True),
        sa.Column("line", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("assist_turn_events"):
        op.drop_table("assist_turn_events")
    if inspector.has_table("assist_turns"):
        op.drop_table("assist_turns")
