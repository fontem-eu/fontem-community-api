"""The default briefings, for the accounts that were there before them.

046 gave every new account a watch on the briefings with a default volume
(the European Parliament's debates). The owner decided on 2026-12-14 that the
accounts already there get them too. Each gets one ordinary watch, EU-wide, at
the briefing's default volume, to change or remove like any other.

Not given to an account that

- already watches the briefing, in whatever regions: they chose;
- was made after the briefing: it got the watch at sign-up, so one without it
  has removed it.

``origin`` is 'default', as at sign-up: someone holding nothing else has still
not chosen anything, and keeps seeing the front page a visitor sees.

Revision ID: 047
Revises: 046
"""
import secrets
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "047"
down_revision: Union[str, None] = "046"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_WITHOUT = """
SELECT u.id AS user_id, g.id AS group_id, g.default_volume AS volume
FROM users u
JOIN query_groups g ON g.default_volume IS NOT NULL AND g.visibility = 'public'
WHERE u.created_at < g.created_at
  AND NOT EXISTS (SELECT 1 FROM watches w WHERE w.user_id = u.id AND w.group_id = g.id)
"""

_GIVE = """
INSERT INTO watches (id, user_id, group_id, nuts, volume_per_week, token, origin,
                     created_at, updated_at)
VALUES (gen_random_uuid(), :user_id, :group_id, ARRAY['EU'], :volume, :token, 'default',
        NOW(), NOW())
"""


def upgrade() -> None:
    conn = op.get_bind()
    for row in conn.execute(sa.text(_WITHOUT)).mappings().all():
        # The token is the feed's only credential, made as the service makes it.
        conn.execute(sa.text(_GIVE), {**row, "token": secrets.token_urlsafe(32)})


def downgrade() -> None:
    op.get_bind().execute(sa.text(
        "DELETE FROM watches w USING users u, query_groups g"
        " WHERE w.user_id = u.id AND w.group_id = g.id AND w.origin = 'default'"
        " AND u.created_at < g.created_at"))
