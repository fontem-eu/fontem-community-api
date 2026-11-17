"""What signed-out visitors' chat turns cost us, together, per day.

For the visitors' daily cap (src/assistant/spending.py VisitorSpend): since
2026-11-17 their turns run on the hosted model, which bills per token. One row
per UTC day, in millionths of a euro, kept for a month.

Revision ID: 041
Revises: 040
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "041"
down_revision: Union[str, None] = "040"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Guarded like 039: revision ids collide across branches, and a replay over a
    # table that is already there must not fail the deploy.
    if sa.inspect(op.get_bind()).has_table("assist_visitor_spend"):
        return
    op.create_table(
        "assist_visitor_spend",
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("micro_eur", sa.BigInteger(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("assist_visitor_spend"):
        op.drop_table("assist_visitor_spend")
