"""Queries answered from the search bar.

One row per query the router sent to the assistant, or decided not to: what
was asked, which layer routed it where, and, for an answered one, the answer,
its verdicts, the data it found missing, how many of its figures traced back
to the data, its charts and the story made from it. See src/ask/service.py.

Guarded on table existence like 030-035.

Revision ID: 036
Revises: 035
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, UUID

revision: str = "036"
down_revision: Union[str, None] = "035"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("ask_queries"):
        return
    op.create_table(
        "ask_queries",
        sa.Column("id", UUID(as_uuid=False), primary_key=True),
        sa.Column("user_id", UUID(as_uuid=False),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
        sa.Column("query", sa.Text(), nullable=False),
        sa.Column("quote", sa.Text(), nullable=False, server_default=""),
        sa.Column("source_url", sa.Text(), nullable=False, server_default=""),
        sa.Column("route", sa.Text(), nullable=False),
        sa.Column("route_layer", sa.Text(), nullable=False),
        sa.Column("route_confidence", sa.Float(), nullable=False, server_default="0"),
        sa.Column("status", sa.Text(), nullable=False, server_default="routed"),
        sa.Column("conversation_key", sa.Text(), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("answer", sa.Text(), nullable=False, server_default=""),
        sa.Column("verdicts", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("gaps", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("grounding", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("charts", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("story_id", UUID(as_uuid=False),
                  sa.ForeignKey("reports.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("finished_at", TIMESTAMP(timezone=True), nullable=True),
    )
    op.create_index("ix_ask_queries_user_created", "ask_queries", ["user_id", "created_at"])
    op.create_index("ix_ask_queries_created", "ask_queries", ["created_at"])


def downgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("ask_queries"):
        return
    op.drop_index("ix_ask_queries_created", table_name="ask_queries")
    op.drop_index("ix_ask_queries_user_created", table_name="ask_queries")
    op.drop_table("ask_queries")
