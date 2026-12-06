"""A contract card carries the contract's CPV code.

The feed can then be read by what is being bought: the home page's theme
chips ask for one CPV division (``GET /briefings/{slug}?cpv=45``), and the
filter reads ``facets->>'cpv'``. The code is the contract's own
(``c.cpv``, eight digits); a division is its first two.

Unlike 024 and 025 this does not replace the query's text: it inserts the
one facet after ``kind: 'contract',`` in whatever text is stored, so an
admin edit made since keeps everything else. Guarded three ways — the
anchor is there, the contract is bound as ``c`` (the facet reads
``c.cpv``), and no ``cpv:`` facet exists yet — so a text that does not
look like the one this was written for is left alone, and a second run
changes nothing.

Rows already in the feed gain the facet when the next scan re-reads them
(the facets the query emits replace the stored ones): within a week for the
runner's re-read window, and the four-week briefing window fills as older
rows age out.

Revision ID: 044
Revises: 043
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "044"
down_revision: Union[str, None] = "043"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ANCHOR = "kind: 'contract',"
WITH_CPV = "kind: 'contract',\n    cpv: c.cpv,"


def upgrade() -> None:
    op.get_bind().execute(
        sa.text(
            "UPDATE named_queries SET query = replace(query, :anchor, :with_cpv), "
            "updated_at = NOW() "
            "WHERE slug = 'public-contracts' "
            "AND strpos(query, :anchor) > 0 "
            "AND strpos(query, '(c:Contract)') > 0 "
            "AND strpos(query, 'cpv:') = 0"
        ),
        {"anchor": ANCHOR, "with_cpv": WITH_CPV},
    )


def downgrade() -> None:
    op.get_bind().execute(
        sa.text(
            "UPDATE named_queries SET query = replace(query, :with_cpv, :anchor), "
            "updated_at = NOW() WHERE slug = 'public-contracts'"
        ),
        {"anchor": ANCHOR, "with_cpv": WITH_CPV},
    )
