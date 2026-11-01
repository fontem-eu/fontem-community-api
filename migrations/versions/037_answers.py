"""Structured answers: questions answered by the assistant, kept.

Two tables: ``answers`` (the question, who owns it, who may see it) and
``answer_revisions`` (each version of the text, never changed once written),
plus a link from each search-bar query to the answer it produced. See
src/ask/answers.py and src/ask/service.py.

Guarded on table and column existence like 030-036.

Revision ID: 037
Revises: 036
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, UUID

revision: str = "037"
down_revision: Union[str, None] = "036"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_EMPTY_LIST = sa.text("'[]'::jsonb")


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("answers"):
        op.create_table(
            "answers",
            sa.Column("id", UUID(as_uuid=False), primary_key=True),
            sa.Column("owner_id", UUID(as_uuid=False),
                      sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
            sa.Column("question", sa.Text(), nullable=False),
            sa.Column("quote", sa.Text(), nullable=False, server_default=""),
            sa.Column("source_url", sa.Text(), nullable=False, server_default=""),
            sa.Column("route", sa.Text(), nullable=False),
            sa.Column("visibility", sa.Text(), nullable=False, server_default="private"),
            sa.Column("status", sa.Text(), nullable=False, server_default="answering"),
            sa.Column("revision", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("summary", sa.Text(), nullable=False, server_default=""),
            sa.Column("check_verdict", sa.Text(), nullable=True),
            sa.Column("check_reason", sa.Text(), nullable=False, server_default=""),
            sa.Column("check_categories", JSONB(), nullable=False, server_default=_EMPTY_LIST),
            sa.Column("removed_reason", sa.Text(), nullable=False, server_default=""),
            sa.Column("removed_by", UUID(as_uuid=False),
                      sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_at", TIMESTAMP(timezone=True), nullable=False,
                      server_default=sa.text("now()")),
            sa.Column("updated_at", TIMESTAMP(timezone=True), nullable=False,
                      server_default=sa.text("now()")),
            sa.Column("published_at", TIMESTAMP(timezone=True), nullable=True),
            sa.CheckConstraint("visibility IN ('private', 'pending', 'public', 'removed')",
                               name="ck_answers_visibility"),
        )
        op.create_index("ix_answers_owner_updated", "answers", ["owner_id", "updated_at"])
        op.create_index("ix_answers_visibility_published", "answers",
                        ["visibility", "published_at"])
    if not inspector.has_table("answer_revisions"):
        op.create_table(
            "answer_revisions",
            sa.Column("answer_id", UUID(as_uuid=False),
                      sa.ForeignKey("answers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("n", sa.Integer(), nullable=False),
            sa.Column("body_md", sa.Text(), nullable=False, server_default=""),
            sa.Column("charts", JSONB(), nullable=False, server_default=_EMPTY_LIST),
            sa.Column("verdicts", JSONB(), nullable=False, server_default=_EMPTY_LIST),
            sa.Column("gaps", JSONB(), nullable=False, server_default=_EMPTY_LIST),
            sa.Column("grounding", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
            sa.Column("instruction", sa.Text(), nullable=False, server_default=""),
            sa.Column("requested_by", UUID(as_uuid=False),
                      sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("requested_as", sa.Text(), nullable=False, server_default="asker"),
            sa.Column("model", sa.Text(), nullable=True),
            sa.Column("created_at", TIMESTAMP(timezone=True), nullable=False,
                      server_default=sa.text("now()")),
            sa.PrimaryKeyConstraint("answer_id", "n"),
        )
    columns = {c["name"] for c in inspector.get_columns("ask_queries")}
    if "answer_id" not in columns:
        op.add_column("ask_queries", sa.Column(
            "answer_id", UUID(as_uuid=False),
            sa.ForeignKey("answers.id", ondelete="SET NULL"), nullable=True))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "answer_id" in {c["name"] for c in inspector.get_columns("ask_queries")}:
        op.drop_column("ask_queries", "answer_id")
    if inspector.has_table("answer_revisions"):
        op.drop_table("answer_revisions")
    if inspector.has_table("answers"):
        op.drop_index("ix_answers_visibility_published", table_name="answers")
        op.drop_index("ix_answers_owner_updated", table_name="answers")
        op.drop_table("answers")
