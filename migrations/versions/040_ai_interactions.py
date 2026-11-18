"""Every exchange with the assistant, kept for the administrators.

The record behind the admin AI activity view (src/assistant/audit_log.py). One
row per chat turn, question or new version of an answer, kept for its retention
period whatever its owner deletes.

Visitors' questions already in `ask_queries` are copied in, because the privacy
policy has always told visitors that the administrators can read them. Not all of
them: an answer its visitor has since claimed by signing in was promised closed
to the administrators, and one its visitor deleted is gone. Signed-in users'
earlier questions are not copied either: they were asked under a policy that kept
them from the administrators, and the policy that replaces it applies from now on.

Revision ID: 040
Revises: 039
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, UUID

revision: str = "040"
down_revision: Union[str, None] = "039"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: ask_queries.status -> ai_interactions.status.
_BACKFILL = """
INSERT INTO ai_interactions
    (id, created_at, finished_at, surface, asker, user_id, question, details, reply,
     tools, model, cost_micro_eur, duration_ms, status, error, answer_id, ask_id)
SELECT gen_random_uuid(), q.created_at, q.finished_at, 'ask', 'visitor', NULL, q.query,
       jsonb_build_object('quote', q.quote, 'source_url', q.source_url,
                          'route', q.route, 'route_layer', q.route_layer,
                          'route_confidence', q.route_confidence, 'copied_from', 'ask_queries'),
       q.answer, '[]'::jsonb, q.model, 0,
       CASE WHEN q.finished_at IS NULL THEN NULL
            ELSE (EXTRACT(EPOCH FROM (q.finished_at - q.created_at)) * 1000)::int END,
       CASE q.status WHEN 'routed' THEN 'routed'
                     WHEN 'answered' THEN 'ok'
                     WHEN 'refused' THEN 'refused'
                     WHEN 'failed' THEN 'empty'
                     ELSE 'cancelled' END,
       '', q.answer_id, q.id
FROM ask_queries q
LEFT JOIN answers a ON a.id = q.answer_id
WHERE q.user_id IS NULL
  AND (q.status IN ('routed', 'refused') OR (a.id IS NOT NULL AND a.owner_id IS NULL))
"""


def upgrade() -> None:
    # Guarded like 039: revision ids collide across branches, and a replay over
    # a table that is already there must not fail the deploy.
    bind = op.get_bind()
    if sa.inspect(bind).has_table("ai_interactions"):
        return
    op.create_table(
        "ai_interactions",
        sa.Column("id", UUID(as_uuid=False), primary_key=True),
        sa.Column("created_at", TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("finished_at", TIMESTAMP(timezone=True), nullable=True),
        sa.Column("surface", sa.Text(), nullable=False),
        sa.Column("asker", sa.Text(), nullable=False),
        sa.Column("user_id", UUID(as_uuid=False),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("question", sa.Text(), nullable=False, server_default=""),
        sa.Column("details", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("reply", sa.Text(), nullable=False, server_default=""),
        sa.Column("tools", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("locale", sa.Text(), nullable=True),
        sa.Column("tokens_in", sa.Integer(), nullable=True),
        sa.Column("tokens_out", sa.Integer(), nullable=True),
        sa.Column("tokens_cached", sa.Integer(), nullable=True),
        sa.Column("cost_micro_eur", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default="ok"),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("conversation_key", sa.Text(), nullable=True),
        sa.Column("answer_id", UUID(as_uuid=False), nullable=True),
        sa.Column("ask_id", UUID(as_uuid=False), nullable=True),
        sa.CheckConstraint("surface IN ('chat', 'ask', 'ask_revision')",
                           name="ck_ai_interactions_surface"),
        sa.CheckConstraint("asker IN ('user', 'visitor')", name="ck_ai_interactions_asker"),
    )
    op.create_index("ix_ai_interactions_created", "ai_interactions",
                    [sa.text("created_at DESC"), sa.text("id DESC")])
    op.create_index("ix_ai_interactions_user_created", "ai_interactions",
                    ["user_id", "created_at"])
    op.create_index("ix_ai_interactions_surface_created", "ai_interactions",
                    ["surface", "created_at"])
    if sa.inspect(bind).has_table("ask_queries"):
        op.execute(_BACKFILL)


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("ai_interactions"):
        op.drop_table("ai_interactions")
