"""Which answers the administrators may read while they are private.

The administrators read what is asked from the day the privacy policy says so
(src/assistant/audit_log.py). Answers written before it were written under a
policy that kept a signed-in user's private answer from them, so those keep that
promise: every existing row is marked not reviewable, every new one is.

Revision ID: 042
Revises: 041
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "042"
down_revision: Union[str, None] = "041"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("answers")}


def upgrade() -> None:
    if "reviewable" in _columns():
        return
    # Added as false, which is what every answer already here gets, and only
    # then given the default for the answers still to come.
    op.add_column("answers", sa.Column("reviewable", sa.Boolean(), nullable=False,
                                       server_default=sa.false()))
    op.alter_column("answers", "reviewable", server_default=sa.true())


def downgrade() -> None:
    if "reviewable" in _columns():
        op.drop_column("answers", "reviewable")
