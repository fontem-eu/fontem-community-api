"""Erase one account and everything it owns (GDPR Art. 17).

Shared by DELETE /users/me and the test-data sweep (src/jobs/sweep_test_data),
so an account a test registered is removed exactly as a person's would be.
The caller owns the transaction: nothing here commits.

What was only theirs goes: their stories, chats, discussions, reviews,
comments, drafts, photos and avatar. Their mark on what is someone else's is
cleared rather than deleted: a revision, translation, merge or reviewer
invitation in another person's story stays, credited to nobody (the ON
DELETE SET NULL rules of migration 035). tests/unit/test_account_erasure.py
fails when a new reference to users has neither a rule nor a statement here.
"""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.assistant.repository import AssistRepository
from src.services.live_service import LiveService

# A revision of theirs that nothing reaches once their branches and reviews
# are gone: a draft on someone else's story that was never published. One
# that a branch, a review or a later revision still reaches is part of that
# story's history and stays (its author is cleared by the users delete).
_UNREACHABLE_DRAFTS = """
WITH RECURSIVE mine AS (
    SELECT id, report_id FROM doc_revisions WHERE author_id = CAST(:uid AS uuid)
), roots AS (
    SELECT head_revision_id AS id FROM doc_branches
    WHERE report_id IN (SELECT report_id FROM mine)
  UNION SELECT base_revision_id FROM doc_branches
    WHERE report_id IN (SELECT report_id FROM mine)
  UNION SELECT source_head FROM reviews WHERE report_id IN (SELECT report_id FROM mine)
  UNION SELECT target_base FROM reviews WHERE report_id IN (SELECT report_id FROM mine)
  UNION SELECT merged_revision_id FROM reviews WHERE report_id IN (SELECT report_id FROM mine)
), reachable AS (
    SELECT r.id, r.parent_id FROM doc_revisions r WHERE r.id IN (SELECT id FROM roots)
  UNION
    SELECT p.id, p.parent_id FROM doc_revisions p JOIN reachable c ON p.id = c.parent_id
)
DELETE FROM doc_revisions
WHERE id IN (SELECT id FROM mine) AND id NOT IN (SELECT id FROM reachable)
"""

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
    # Their proposals and draft branches on other people's stories, here
    # rather than by cascade at the end, so that the drafts they leave
    # unreachable can go next.
    "DELETE FROM reviews WHERE author_id = :uid",
    "DELETE FROM doc_branches WHERE owner_id = :uid",
    _UNREACHABLE_DRAFTS,
    "DELETE FROM group_members WHERE user_id = :uid",
    "DELETE FROM user_roles WHERE user_id = :uid",
    "DELETE FROM activity_log WHERE actor_id = :uid",
    "DELETE FROM users WHERE id = :uid",
)

# What they keep in object storage, read before the rows that name it go:
# the photos on their discussions, posts and the replies under them (which
# cascade), and the uploads of their stories, kept under the story's id.
_STORED = """
WITH RECURSIVE posts AS (
    SELECT id FROM discussion_posts
    WHERE author_id = CAST(:uid AS uuid)
       OR discussion_id IN (SELECT id FROM discussions WHERE author_id = CAST(:uid AS uuid))
  UNION
    SELECT p.id FROM discussion_posts p JOIN posts ON p.reply_to = posts.id
)
SELECT storage_key AS prefix FROM discussion_photos
WHERE author_id = CAST(:uid AS uuid) OR post_id IN (SELECT id FROM posts)
UNION ALL
SELECT id::text || '/' FROM reports WHERE created_by = CAST(:uid AS uuid)
"""


async def erase_account(
    session: AsyncSession, assist_repo: AssistRepository, live: LiveService, uid: str,
) -> list[str]:
    """Delete the account ``uid`` and its data, in FK-safe order.

    Returns the object-storage prefixes that held their files. Delete them
    once the transaction commits: before it, a rollback would leave rows
    naming objects that are gone.
    """
    stored = await session.execute(text(_STORED), {"uid": uid})
    # Avatars are stored under the user's own id.
    prefixes = [row.prefix for row in stored] + [f"{uid}/"]
    # Assist conversations (and their messages via FK cascade)
    await assist_repo.delete_user_conversations(uid)
    # The live change log names actors and audiences by id with no foreign
    # key (it is pruned, not cascaded). Seen marks, notifications,
    # achievements and tours cascade with the user row below.
    await live.forget_user(uid)
    for stmt in ERASE_STATEMENTS:
        await session.execute(text(stmt), {"uid": uid})
    return prefixes
