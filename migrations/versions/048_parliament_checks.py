"""The European Parliament's speeches, fact-checked (src/parliament_checks).

Two tables: the speeches the checks have read (`parliament_checked_speeches`),
and each claim in them with its quote, its verdict and the answer page that
explains it (`parliament_claims`). And the account the checks are kept under:
the owner decided on 2026-12-17 that they run as Dargle's own, not as a
person's. It has no password and an address under `.invalid`, a name reserved
so that it can never receive mail, so nobody can sign in as it.

Revision ID: 048
Revises: 047
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import TIMESTAMP, UUID

revision: str = "048"
down_revision: Union[str, None] = "047"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: src/parliament_checks FACT_CHECKER_ID / _EMAIL / _NAME; a test keeps them equal.
FACT_CHECKER_ID = "6f1e2a4c-9b7d-4e21-8c3a-fac7c4ec0001"
FACT_CHECKER_EMAIL = "fact-checker@dargle.invalid"
FACT_CHECKER_NAME = "Dargle fact checker"


def upgrade() -> None:
    bind = op.get_bind()
    # Guarded like 039 and 040: a replay over tables already there must not
    # fail the deploy.
    if not sa.inspect(bind).has_table("parliament_checked_speeches"):
        op.create_table(
            "parliament_checked_speeches",
            sa.Column("speech_id", sa.Text(), primary_key=True),
            sa.Column("debate_id", sa.Text(), nullable=False),
            sa.Column("sitting_date", sa.Date(), nullable=False),
            sa.Column("person_id", sa.Text(), nullable=True),
            sa.Column("language", sa.Text(), nullable=False, server_default=""),
            sa.Column("report_url", sa.Text(), nullable=False, server_default=""),
            sa.Column("claims", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("listed_at", TIMESTAMP(timezone=True), nullable=False,
                      server_default=sa.text("now()")),
        )
        op.create_index("ix_parliament_checked_speeches_date",
                        "parliament_checked_speeches", ["sitting_date"])
    if not sa.inspect(bind).has_table("parliament_claims"):
        op.create_table(
            "parliament_claims",
            sa.Column("id", UUID(as_uuid=False), primary_key=True),
            sa.Column("speech_id", sa.Text(),
                      sa.ForeignKey("parliament_checked_speeches.speech_id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("debate_id", sa.Text(), nullable=False),
            sa.Column("sitting_date", sa.Date(), nullable=False),
            sa.Column("person_id", sa.Text(), nullable=True),
            sa.Column("position", sa.Integer(), nullable=False),
            sa.Column("quote", sa.Text(), nullable=False, server_default=""),
            sa.Column("quote_en", sa.Text(), nullable=False, server_default=""),
            sa.Column("claim", sa.Text(), nullable=False),
            sa.Column("question", sa.Text(), nullable=False),
            sa.Column("in_scope", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("status", sa.Text(), nullable=False, server_default="listed"),
            sa.Column("verdict", sa.Text(), nullable=True),
            sa.Column("summary", sa.Text(), nullable=False, server_default=""),
            sa.Column("answer_id", UUID(as_uuid=False), nullable=True),
            sa.Column("published", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("error", sa.Text(), nullable=False, server_default=""),
            sa.Column("checked_at", TIMESTAMP(timezone=True), nullable=True),
            sa.UniqueConstraint("speech_id", "position",
                                name="uq_parliament_claims_speech_position"),
            sa.CheckConstraint(
                "status IN ('listed', 'checking', 'checked', 'failed', 'out_of_scope')",
                name="ck_parliament_claims_status"),
        )
        op.create_index("ix_parliament_claims_debate", "parliament_claims", ["debate_id"])
        op.create_index("ix_parliament_claims_person", "parliament_claims",
                        ["person_id", "sitting_date"])
        op.create_index("ix_parliament_claims_status", "parliament_claims",
                        ["status", "sitting_date"])
    bind.execute(sa.text(
        "INSERT INTO users (id, email, name, trust_level, created_at, failed_login_attempts) "
        "VALUES (:id, :email, :name, 'new_user', now(), 0) ON CONFLICT DO NOTHING"),
        {"id": FACT_CHECKER_ID, "email": FACT_CHECKER_EMAIL, "name": FACT_CHECKER_NAME})


def downgrade() -> None:
    # The account stays: the answers it owns are pages people may have linked to.
    op.drop_table("parliament_claims")
    op.drop_table("parliament_checked_speeches")
