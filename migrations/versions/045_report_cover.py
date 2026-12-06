"""A data story's cover: an image of one of its charts.

``reports.cover_image`` holds the ``/uploads/<report_id>/<file>`` reference
of the image, which the story's editor captures from a chart in the story
and uploads (POST /data-stories/{id}/cover). Readers get it signed like
every other story image. Null: no cover, and the cards show none.

Guarded: revision ids collide across branches here, and a column already
added under another id must not fail the deploy.

Revision ID: 045
Revises: 044
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "045"
down_revision: Union[str, None] = "044"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.get_bind().execute(sa.text("ALTER TABLE reports ADD COLUMN IF NOT EXISTS cover_image TEXT"))


def downgrade() -> None:
    op.get_bind().execute(sa.text("ALTER TABLE reports DROP COLUMN IF EXISTS cover_image"))
