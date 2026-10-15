"""The e2e mailbox: messages written in place of Brevo where MAIL_MOCK is set.

A new table only, guarded like 030/031: a database built by create_all
already has it. It stays empty in production, where MAIL_MOCK is unset.

Revision ID: 032
Revises: 031
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "032"
down_revision: Union[str, None] = "031"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "mock_mail_messages"
_TS = sa.dialects.postgresql.TIMESTAMP(timezone=True)


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(_TABLE):
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=False), primary_key=True),
        sa.Column("to_email", sa.Text, nullable=False),
        sa.Column("from_email", sa.Text, nullable=False, server_default=""),
        sa.Column("from_name", sa.Text, nullable=False, server_default=""),
        sa.Column("reply_to", sa.Text, nullable=False, server_default=""),
        sa.Column("subject", sa.Text, nullable=False, server_default=""),
        sa.Column("text_body", sa.Text, nullable=False, server_default=""),
        sa.Column("html_body", sa.Text, nullable=False, server_default=""),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_mock_mail_to_created", _TABLE, ["to_email", "created_at"])


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(_TABLE):
        op.drop_index("ix_mock_mail_to_created", table_name=_TABLE)
        op.drop_table(_TABLE)
