"""Every reference to users is handled when an account is erased.

DELETE /users/me failed for anyone who had reviewed, revised or translated
someone else's story: six foreign keys to users had no ON DELETE rule and no
statement in the erasure, so the last DELETE FROM users hit one of them and
the account stayed (migration 035). A new reference added without a rule
fails here rather than on a person's erasure in production.
"""
# pylint: disable=missing-function-docstring
from __future__ import annotations

import re

from src.infra.postgres.models import Base
from src.services.account_erasure import ERASE_STATEMENTS


def _references_to_users():
    for table in Base.metadata.sorted_tables:
        for fk in table.foreign_keys:
            if fk.column.table.name == "users":
                yield table.name, fk.parent.name, fk.ondelete


def _cleared_by_a_statement(table: str, column: str) -> bool:
    return any(re.search(rf"\b(DELETE FROM|UPDATE) {table}\b", stmt)
               and re.search(rf"\b{column}\b", stmt) for stmt in ERASE_STATEMENTS)


def test_every_reference_to_users_has_a_rule_or_a_statement():
    unhandled = sorted(
        f"{table}.{column}" for table, column, ondelete in _references_to_users()
        if ondelete not in ("CASCADE", "SET NULL") and not _cleared_by_a_statement(table, column)
    )
    assert unhandled == []


def test_the_check_sees_the_references():
    # Guard the guard: a walk that found nothing would pass whatever the schema.
    found = {(table, column) for table, column, _ in _references_to_users()}
    assert {("reports", "created_by"), ("reviews", "author_id"),
            ("doc_revisions", "author_id"), ("report_translations", "created_by")} <= found


def test_what_is_someone_elses_is_cleared_not_deleted():
    rules = {(table, column): ondelete for table, column, ondelete in _references_to_users()}
    for reference in (("doc_revisions", "author_id"), ("report_translations", "created_by"),
                      ("reviews", "merged_by"), ("review_reviewers", "invited_by")):
        assert rules[reference] == "SET NULL", reference
