"""The bell: telling people about discussion posts they asked, by taking part, to hear about.

A post is announced when it becomes public — when the moderation check
publishes it, or a moderator does — never when it is written: until then
nobody but its author may read it. A post that stops being public (removed,
held after reports, blocked by a moderator) is withdrawn from every bell it
reached. Who is told, and why, is described in src/domain/notification.py.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime

from src.domain.discussion import Discussion, Post
from src.domain.notification import REASONS, Notification
from src.repositories.discussion_repository import DiscussionRepository
from src.repositories.notification_repository import NotificationRepository
from src.repositories.user_repository import UserRepository
from src.services.live_service import LiveService

logger = logging.getLogger(__name__)

PAGE = 20
MAX_PAGE = 50
#: How much of a post the bell quotes.
EXCERPT_CHARS = 160

_RANK = {reason: i for i, reason in enumerate(REASONS)}


def _thread_reason(uid: str, replied_to: str | None, starter: str | None,
                   commenters: set[str]) -> str:
    """Why a follower hears of a comment: the strongest tie they have."""
    if uid == replied_to:
        return "reply_to_you"
    if uid == starter:
        return "your_discussion"
    return "joined_discussion" if uid in commenters else "following"


def _offer(chosen: dict[str, str], post: Post, user_id: str | None, reason: str) -> None:
    """Keep the strongest reason per reader; never tell an author of their own post."""
    if not user_id or user_id == post.author_id:
        return
    if user_id not in chosen or _RANK[reason] < _RANK[chosen[user_id]]:
        chosen[user_id] = reason


def _excerpt(body_md: str) -> str:
    """A line of the post: markdown punctuation dropped, whitespace folded."""
    text = re.sub(r"[`*_>#\[\]]", "", body_md or "")
    text = re.sub(r"\(https?://[^)]*\)", "", text)
    text = " ".join(text.split())
    return text if len(text) <= EXCERPT_CHARS else text[:EXCERPT_CHARS - 1].rstrip() + "…"


class NotificationService:
    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        repo: NotificationRepository,
        discussions: DiscussionRepository,
        users: UserRepository,
        story_editors=None,
        live: LiveService | None = None,
    ) -> None:
        """``story_editors(story_id) -> list[user_id]`` names the people who own
        or edit a story (ReportService.editors); optional so a test that is not
        about stories need not build one."""
        self._repo = repo
        self._discussions = discussions
        self._users = users
        self._story_editors = story_editors
        self._live = live

    # ── making them ──────────────────────────────────────────

    async def post_published(self, post: Post) -> list[Notification]:
        """Tell everyone who should hear of a post that just became public."""
        thread = await self._discussions.get(post.discussion_id)
        if thread is None:
            return []
        recipients = await self._recipients(post, thread)
        if not recipients:
            return []
        data = {
            "title": thread.title, "entity_type": thread.entity_type,
            "entity_id": thread.entity_id, "entity_label": thread.entity_label,
            "excerpt": _excerpt(post.body_md), "is_opening": post.is_opening,
        }
        made = await self._repo.add_many([
            Notification(user_id=uid, reason=reason, subject_id=thread.id,
                         object_id=post.id, actor_id=post.author_id, data=data)
            for uid, reason in recipients.items()
        ])
        if made and self._live is not None:
            await self._live.publish(
                "discussion", thread.id, "notification", post.id, "created",
                audience=[n.user_id for n in made], actor_id=post.author_id)
        return made

    async def _recipients(self, post: Post, thread: Discussion) -> dict[str, str]:
        if post.is_opening:
            return await self._story_recipients(post, thread)
        return await self._thread_recipients(post, thread)

    async def _story_recipients(self, post: Post, thread: Discussion) -> dict[str, str]:
        """A new discussion. Its only audience so far is the story's people,
        who did not start it and may not know it exists."""
        chosen: dict[str, str] = {}
        if thread.entity_type == "story" and self._story_editors is not None:
            for uid in await self._story_editors(thread.entity_id):
                _offer(chosen, post, uid, "story_discussion")
        return chosen

    async def _thread_recipients(self, post: Post, thread: Discussion) -> dict[str, str]:
        """A comment. Followers only: starting or commenting follows, and
        unfollowing is how a reader says enough."""
        replied_to = None
        if post.reply_to:
            parent = await self._discussions.get_post(post.reply_to)
            if parent is not None and parent.status == "published":
                replied_to = parent.author_id
        commenters = {p.author_id for p in await self._discussions.posts(thread.id)
                      if p.status == "published" and not p.is_opening and p.id != post.id}
        chosen: dict[str, str] = {}
        for uid in await self._discussions.followers(thread.id):
            _offer(chosen, post, uid, _thread_reason(uid, replied_to, thread.author_id, commenters))
        return chosen

    async def post_withdrawn(self, post: Post) -> None:
        """A post stopped being public: it leaves every bell it reached."""
        users = await self._repo.withdraw(post.id)
        if users and self._live is not None:
            await self._live.publish(
                "discussion", post.discussion_id, "notification", post.id, "deleted",
                audience=users)

    # ── reading them ─────────────────────────────────────────

    async def list(self, user_id: str, *, limit: int = PAGE,
                   before: tuple[datetime, str] | None = None) -> dict:
        limit = max(1, min(limit, MAX_PAGE))
        rows = await self._repo.list_for_user(user_id, limit=limit + 1, before=before)
        more, rows = len(rows) > limit, rows[:limit]
        names: dict[str, str | None] = {}
        for actor in {n.actor_id for n in rows if n.actor_id}:
            u = await self._users.get_by_id(actor)
            names[actor] = u.name if u else None
        last = rows[-1] if rows else None
        return {
            "items": [self._view(n, names) for n in rows],
            "unread": await self._repo.unread_count(user_id),
            "next": f"{last.created_at.isoformat()}|{last.id}" if more and last else None,
        }

    @staticmethod
    def _view(n: Notification, names: dict[str, str | None]) -> dict:
        if n.kind == "achievement":
            # The bell words it from the code; there is no thread to open.
            return {
                "id": n.id, "kind": n.kind, "reason": n.reason, "code": n.object_id,
                "created_at": n.created_at.isoformat() if n.created_at else None,
                "read": n.read_at is not None,
            }
        return {
            "id": n.id, "kind": n.kind, "reason": n.reason,
            "discussion_id": n.subject_id, "post_id": n.object_id,
            "actor": {"id": n.actor_id, "name": names.get(n.actor_id or "")},
            "title": n.data.get("title"), "excerpt": n.data.get("excerpt"),
            "entity_type": n.data.get("entity_type"), "entity_id": n.data.get("entity_id"),
            "entity_label": n.data.get("entity_label"),
            "is_opening": bool(n.data.get("is_opening")),
            "created_at": n.created_at.isoformat() if n.created_at else None,
            "read": n.read_at is not None,
        }

    async def unread(self, user_id: str) -> int:
        return await self._repo.unread_count(user_id)

    async def mark_read(self, user_id: str, *, ids: list[str] | None = None,
                        discussion_id: str | None = None, everything: bool = False) -> int:
        changed = await self._repo.mark_read(user_id, ids=ids, subject_id=discussion_id,
                                             everything=everything)
        if changed and self._live is not None:
            # The user's other tabs: their bells should drop the count too.
            await self._live.publish("user", user_id, "notification", discussion_id or "*",
                                     "updated", audience=[user_id])
        return await self._repo.unread_count(user_id)
