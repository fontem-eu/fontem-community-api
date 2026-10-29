"""Erase one account and everything it owns (GDPR Art. 17).

Shared by DELETE /users/me and the test-data sweep (src/jobs/sweep_test_data),
so an account a test registered is removed exactly as a person's would be.
The caller owns the transaction: nothing here commits.
"""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.assistant.repository import AssistRepository
from src.services.live_service import LiveService

# Tables referencing users.id, ordered to satisfy FK constraints.
# Most have no cascade so we delete them explicitly. Reports cascade
# to sections / section_versions / report_access / conversations via
# ON DELETE CASCADE on the report_id FK in each child table.
ERASE_STATEMENTS = (
    "DELETE FROM conversations WHERE user_id = :uid",
    "DELETE FROM flags WHERE flagged_by = :uid",
    "DELETE FROM sanctions WHERE user_id = :uid OR applied_by = :uid",
    "DELETE FROM moderation_log WHERE actor_id = :uid",
    "DELETE FROM issue_votes WHERE user_id = :uid",
    "DELETE FROM comments WHERE author_id = :uid",
    "DELETE FROM issues WHERE created_by = :uid",
    "UPDATE sections SET lock_holder = NULL WHERE lock_holder = :uid",
    # Versions on other people's reports — own-report versions
    # cascade-delete with the report itself.
    (
        "DELETE FROM section_versions "
        "WHERE saved_by = :uid AND section_id NOT IN ("
        "  SELECT id FROM sections WHERE report_id IN ("
        "    SELECT id FROM reports WHERE created_by = :uid"
        "  )"
        ")"
    ),
    "DELETE FROM report_access WHERE user_id = :uid",
    "DELETE FROM reports WHERE created_by = :uid",
    "DELETE FROM group_members WHERE user_id = :uid",
    "DELETE FROM user_roles WHERE user_id = :uid",
    "DELETE FROM activity_log WHERE actor_id = :uid",
    "DELETE FROM users WHERE id = :uid",
)


async def erase_account(
    session: AsyncSession, assist_repo: AssistRepository, live: LiveService, uid: str,
) -> None:
    """Delete the account ``uid`` and its data, in FK-safe order."""
    # Assist conversations (and their messages via FK cascade)
    await assist_repo.delete_user_conversations(uid)
    # The live change log names actors and audiences by id with no foreign
    # key (it is pruned, not cascaded). Seen marks, notifications,
    # achievements and tours cascade with the user row below.
    await live.forget_user(uid)
    for stmt in ERASE_STATEMENTS:
        await session.execute(text(stmt), {"uid": uid})
