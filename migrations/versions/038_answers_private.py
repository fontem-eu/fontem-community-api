"""Every answer starts private; visitors get a key to theirs, and a real allowance.

A visitor's answer used to be public and nobody's. Now it is private to the
browser that asked (``answers.visitor_key_hash``, the hash of a key only that
browser holds), which can revise, publish and delete it. Administrators can
still read visitors' answers; they can no longer read a signed-in user's private
ones (src/ask/answers.py).

``ask_allowance_spends`` is what a visitor has spent, for three windows at once
(src/ask/allowance.py). In a table because the limiter it replaces counted per
process in memory: three pods gave three allowances, and a deploy forgave them
all. Keyed by a keyed hash of the address, kept for no longer than the longest
window.

Answers already public or held without an owner become private. They have no key,
so only an administrator can read them from here on.

Revision ID: 038
Revises: 037
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import TIMESTAMP

revision: str = "038"
down_revision: Union[str, None] = "037"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "visitor_key_hash" not in {c["name"] for c in inspector.get_columns("answers")}:
        op.add_column("answers", sa.Column("visitor_key_hash", sa.Text(), nullable=True))
        op.create_index("ix_answers_visitor_updated", "answers",
                        ["visitor_key_hash", "updated_at"],
                        postgresql_where=sa.text("visitor_key_hash IS NOT NULL"))
        op.create_index("ix_answers_anonymous_created", "answers", ["created_at"],
                        postgresql_where=sa.text("owner_id IS NULL"))
    if not inspector.has_table("ask_allowance_spends"):
        op.create_table(
            "ask_allowance_spends",
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
            sa.Column("subject", sa.Text(), nullable=False),
            sa.Column("kind", sa.Text(), nullable=False),
            sa.Column("spent_at", TIMESTAMP(timezone=True), nullable=False,
                      server_default=sa.text("now()")),
        )
        op.create_index("ix_ask_allowance_subject_spent", "ask_allowance_spends",
                        ["subject", "spent_at"])
        op.create_index("ix_ask_allowance_spent", "ask_allowance_spends", ["spent_at"])
    op.execute("UPDATE answers SET visibility = 'private', published_at = NULL "
               "WHERE owner_id IS NULL AND visibility IN ('public', 'pending')")


def downgrade() -> None:
    op.drop_table("ask_allowance_spends")
    op.drop_index("ix_answers_anonymous_created", table_name="answers")
    op.drop_index("ix_answers_visitor_updated", table_name="answers")
    op.drop_column("answers", "visitor_key_hash")
