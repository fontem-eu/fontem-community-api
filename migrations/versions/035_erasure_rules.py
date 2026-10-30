"""What erasing an account does to other people's stories.

DELETE /users/me could not erase anyone who had reviewed, revised or
translated someone else's story. Six references to users had no ON DELETE
rule and the erasure did not clear them, so its final DELETE FROM users
failed on the foreign key (a 500) and the account stayed.

The rule this sets: what was only theirs goes; their mark on what is someone
else's is cleared.

* reviews.author_id, review_comments.author_id: ON DELETE CASCADE. Their
  proposals, and their comments on anyone's, go with them.
* reviews.merged_by, review_reviewers.invited_by, doc_revisions.author_id,
  report_translations.created_by: ON DELETE SET NULL, and the last two
  become nullable. The merge, the invitation, the revision and the
  translation stay in the other person's story, credited to nobody.

Each key is found by its column, not its name: reviews began as
merge_requests (022), and an environment carries the constraint names of
whichever table it was created as. Guarded on table existence like 030-034.
The downgrade restores the keys without rules; the two columns stay nullable,
since rows may now hold NULL.

Revision ID: 035
Revises: 034
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "035"
down_revision: Union[str, None] = "034"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: (table, column, ON DELETE, becomes nullable)
_RULES = (
    ("reviews", "author_id", "CASCADE", False),
    ("review_comments", "author_id", "CASCADE", False),
    ("reviews", "merged_by", "SET NULL", False),
    ("review_reviewers", "invited_by", "SET NULL", True),
    ("doc_revisions", "author_id", "SET NULL", False),
    ("report_translations", "created_by", "SET NULL", True),
)


def _repoint(table: str, column: str, ondelete: str | None) -> None:
    """Replace the key from table.column to users.id with one that has ``ondelete``."""
    for fk in sa.inspect(op.get_bind()).get_foreign_keys(table):
        if fk["referred_table"] == "users" and fk["constrained_columns"] == [column]:
            op.drop_constraint(fk["name"], table, type_="foreignkey")
    op.create_foreign_key(f"{table}_{column}_fkey", table, "users", [column], ["id"],
                          ondelete=ondelete)


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table, column, ondelete, nullable in _RULES:
        if not inspector.has_table(table):
            continue
        if nullable:
            op.alter_column(table, column, nullable=True)
        _repoint(table, column, ondelete)


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table, column, _ondelete, _nullable in _RULES:
        if inspector.has_table(table):
            _repoint(table, column, None)
