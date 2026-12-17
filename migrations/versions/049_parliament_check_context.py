"""The Parliament fact checks are blind: what each check is told instead.

The owner decided on 2026-12-17 that a check is given the claim, what the
debate was about and the paragraph the claim stands in, never who said it
(src/parliament_checks/context.py). The debate's title is kept with the speech,
and the paragraph, without the speaker's name, group or party, with the claim.
Claims listed before this have neither until `--refresh-context` fills them.

Revision ID: 049
Revises: 048
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "049"
down_revision: Union[str, None] = "048"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has(table: str, column: str) -> bool:
    return column in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    # Guarded like 048: a replay over columns already there must not fail the deploy.
    if not _has("parliament_checked_speeches", "debate_title"):
        op.add_column("parliament_checked_speeches",
                      sa.Column("debate_title", sa.Text(), nullable=False, server_default=""))
    if not _has("parliament_claims", "context"):
        op.add_column("parliament_claims",
                      sa.Column("context", sa.Text(), nullable=False, server_default=""))


def downgrade() -> None:
    op.drop_column("parliament_claims", "context")
    op.drop_column("parliament_checked_speeches", "debate_title")
