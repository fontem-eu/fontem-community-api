"""What each signed-in user's turns cost us, per day.

For the daily cap on them (src/assistant/spending.py). One row per user per UTC
day, in millionths of a euro, kept for a month.

Revision ID: 039
Revises: 038
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision: str = "039"
down_revision: Union[str, None] = "038"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Guarded like 032, 034 and 036: revision ids collide across branches, and a
    # replay over a table that is already there must not fail the deploy.
    if sa.inspect(op.get_bind()).has_table("assist_daily_spend"):
        return
    op.create_table(
        "assist_daily_spend",
        sa.Column("user_id", UUID(as_uuid=False),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("micro_eur", sa.BigInteger(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("assist_daily_spend"):
        op.drop_table("assist_daily_spend")
