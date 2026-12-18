"""The Parliament checks' audit log, the prompts it names, and what each verdict came from.

The owner asked on 2026-12-18 that the model and prompts every speech and claim
were processed with be kept, before re-checking December's claims on another
model: `parliament_processing_log` gets a row per claims step and per check,
never changed afterwards, naming the model, the provider and the prompts by
hash; `llm_prompts` keeps each prompt's text once. A claim says which setup its
verdict came from (`checked_with`), so a run can re-check those from another.

Revision ID: 050
Revises: 049
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "050"
down_revision: Union[str, None] = "049"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _has(table: str, column: str) -> bool:
    return column in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    # Guarded like 048 and 049: a replay must not fail the deploy.
    tables = _tables()
    if "llm_prompts" not in tables:
        op.create_table(
            "llm_prompts",
            sa.Column("sha256", sa.Text(), primary_key=True),
            sa.Column("name", sa.Text(), nullable=False),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("created_at", postgresql.TIMESTAMP(timezone=True), nullable=False,
                      server_default=sa.text("now()")))
    if "parliament_processing_log" not in tables:
        op.create_table(
            "parliament_processing_log",
            sa.Column("id", postgresql.UUID(as_uuid=False), primary_key=True),
            sa.Column("created_at", postgresql.TIMESTAMP(timezone=True), nullable=False,
                      server_default=sa.text("now()")),
            sa.Column("step", sa.Text(), nullable=False),
            sa.Column("speech_id", sa.Text(), nullable=False),
            sa.Column("claim_id", postgresql.UUID(as_uuid=False), nullable=True),
            sa.Column("model", sa.Text(), nullable=False, server_default=""),
            sa.Column("model_id", sa.Text(), nullable=False, server_default=""),
            sa.Column("helper_model", sa.Text(), nullable=False, server_default=""),
            sa.Column("provider", sa.Text(), nullable=False, server_default=""),
            sa.Column("base_url", sa.Text(), nullable=False, server_default=""),
            sa.Column("prices", postgresql.JSONB(), nullable=False,
                      server_default=sa.text("'[]'::jsonb")),
            sa.Column("prompts", postgresql.JSONB(), nullable=False,
                      server_default=sa.text("'{}'::jsonb")),
            sa.Column("code_version", sa.Text(), nullable=False, server_default=""),
            sa.Column("setup", sa.Text(), nullable=False, server_default=""),
            sa.Column("status", sa.Text(), nullable=False, server_default=""),
            sa.Column("verdict", sa.Text(), nullable=True),
            sa.Column("summary", sa.Text(), nullable=False, server_default=""),
            sa.Column("answer_id", postgresql.UUID(as_uuid=False), nullable=True),
            sa.Column("error", sa.Text(), nullable=False, server_default=""),
            sa.Column("request", sa.Text(), nullable=False, server_default=""),
            sa.Column("result", postgresql.JSONB(), nullable=False,
                      server_default=sa.text("'[]'::jsonb")),
            sa.CheckConstraint("step IN ('claims', 'check')", name="ck_parliament_log_step"))
        op.create_index("ix_parliament_log_claim", "parliament_processing_log",
                        ["claim_id", "created_at"])
        op.create_index("ix_parliament_log_speech", "parliament_processing_log",
                        ["speech_id", "created_at"])
        op.create_index("ix_parliament_log_created", "parliament_processing_log",
                        [sa.text("created_at DESC")])
    if not _has("parliament_claims", "checked_with"):
        op.add_column("parliament_claims",
                      sa.Column("checked_with", sa.Text(), nullable=False, server_default=""))


def downgrade() -> None:
    op.drop_column("parliament_claims", "checked_with")
    op.drop_table("parliament_processing_log")
    op.drop_table("llm_prompts")
