"""Discussions in memory, for unit tests. Same rules as the Postgres one."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from src.domain.discussion import Discussion, Photo, Post
from src.repositories.discussion_repository import DiscussionRepository
from src.repositories.user_repository import UserRepository

_EXCERPT = 280


def _now() -> datetime:
    return datetime.now(timezone.utc)


# pylint: disable-next=too-many-public-methods,too-many-instance-attributes
class InMemoryDiscussionRepository(DiscussionRepository):
    def __init__(self, users: UserRepository | None = None) -> None:
        self._users = users
        self._threads: dict[str, Discussion] = {}
        self._posts: dict[str, Post] = {}
        self._next_attempt: dict[str, datetime] = {}
        self._voices: dict[str, set[str]] = {}
        # (discussion_id, user_id) -> last seen
        self._follows: dict[tuple[str, str], datetime] = {}
        # (post_id, user_id) -> resolved?
        self._reports: dict[tuple[str, str], bool] = {}
        self.log_lines: list[dict] = []
        self._photos: dict[str, Photo] = {}

    async def _name(self, user_id: str) -> str:
        if self._users is None:
            return ""
        user = await self._users.get_by_id(user_id)
        return user.name if user else ""

    async def _read_thread(self, thread: Discussion, viewer_id: str | None) -> Discussion:
        posts = [p for p in self._posts.values() if p.discussion_id == thread.id]
        opening = next((p for p in posts if p.is_opening), None)
        voices = self._voices.get(thread.id, set())
        return replace(
            deepcopy(thread),
            voice_count=len(voices),
            comment_count=sum(1 for p in posts if not p.is_opening and p.status == "published"),
            excerpt=(opening.body_md[:_EXCERPT] if opening else ""),
            voiced=viewer_id is not None and viewer_id in voices,
            author_name=await self._name(thread.author_id),
        )

    async def _read_post(self, post: Post) -> Post:
        return replace(
            deepcopy(post),
            author_name=await self._name(post.author_id),
            open_reports=sum(1 for (pid, _), resolved in self._reports.items()
                             if pid == post.id and not resolved),
        )

    # ── threads ───────────────────────────────────────────────

    async def create(self, discussion: Discussion, opening: Post) -> tuple[Discussion, Post]:
        now = _now()
        thread = replace(discussion, id=discussion.id or str(uuid4()), status=opening.status,
                         last_activity_at=now, created_at=now)
        post = replace(opening, id=opening.id or str(uuid4()), discussion_id=thread.id,
                       is_opening=True, created_at=now, updated_at=now)
        self._threads[thread.id] = thread
        self._posts[post.id] = post
        self._next_attempt[post.id] = now
        return await self._read_thread(thread, thread.author_id), await self._read_post(post)

    async def get(self, discussion_id: str, viewer_id: str | None = None) -> Discussion | None:
        thread = self._threads.get(discussion_id)
        return await self._read_thread(thread, viewer_id) if thread else None

    # pylint: disable-next=too-many-arguments
    async def list_for_entity(
        self, entity_type: str, entity_id: str, *, viewer_id: str | None,
        sort: str, limit: int, offset: int,
    ) -> list[Discussion]:
        rows = [
            await self._read_thread(t, viewer_id) for t in self._threads.values()
            if t.entity_type == entity_type and t.entity_id == entity_id
            and (t.status == "published"
                 or (viewer_id is not None and t.author_id == viewer_id and t.status != "removed"))
        ]
        rows.sort(key=lambda t: t.last_activity_at, reverse=True)
        if sort == "voices":
            rows.sort(key=lambda t: t.voice_count, reverse=True)
        return rows[offset:offset + limit]

    async def list_recent(self, *, limit: int, offset: int) -> list[Discussion]:
        rows = [await self._read_thread(t, None) for t in self._threads.values()
                if t.status == "published"]
        rows.sort(key=lambda t: t.last_activity_at, reverse=True)
        return rows[offset:offset + limit]

    async def counts(self, entity_type: str, entity_ids: list[str]) -> dict[str, int]:
        out: dict[str, int] = {}
        for t in self._threads.values():
            if t.entity_type == entity_type and t.entity_id in entity_ids and t.status == "published":
                out[t.entity_id] = out.get(t.entity_id, 0) + 1
        return out

    # ── posts ─────────────────────────────────────────────────

    async def add_post(self, post: Post) -> Post:
        now = _now()
        stored = replace(post, id=post.id or str(uuid4()), is_opening=False,
                         created_at=now, updated_at=now)
        self._posts[stored.id] = stored
        self._next_attempt[stored.id] = now
        return await self._read_post(stored)

    async def get_post(self, post_id: str) -> Post | None:
        post = self._posts.get(post_id)
        return await self._read_post(post) if post else None

    async def posts(self, discussion_id: str) -> list[Post]:
        rows = [p for p in self._posts.values() if p.discussion_id == discussion_id]
        rows.sort(key=lambda p: p.created_at)
        return [await self._read_post(p) for p in rows]

    async def update_post(self, post_id: str, **fields) -> Post | None:
        if not self._apply(post_id, fields):
            return None
        return await self.get_post(post_id)

    def _apply(self, post_id: str, fields: dict) -> bool:
        post = self._posts.get(post_id)
        if post is None:
            return False
        if "next_attempt_at" in fields:
            self._next_attempt[post_id] = fields.pop("next_attempt_at")
        updated = replace(post, **fields, updated_at=_now())
        self._posts[post_id] = updated
        status = fields.get("status")
        thread = self._threads[post.discussion_id]
        if status is not None and post.is_opening:
            thread.status = status
        if status == "published":
            thread.last_activity_at = _now()
        return True

    # ── voices ────────────────────────────────────────────────

    async def set_voice(self, discussion_id: str, user_id: str, on: bool) -> None:
        voices = self._voices.setdefault(discussion_id, set())
        if on:
            voices.add(user_id)
        else:
            voices.discard(user_id)

    # ── following ─────────────────────────────────────────────

    async def set_follow(self, discussion_id: str, user_id: str, on: bool) -> None:
        key = (discussion_id, user_id)
        if on:
            self._follows.setdefault(key, _now())
        else:
            self._follows.pop(key, None)

    async def is_following(self, discussion_id: str, user_id: str) -> bool:
        return (discussion_id, user_id) in self._follows

    async def followers(self, discussion_id: str) -> list[str]:
        return [u for (d, u) in self._follows if d == discussion_id]

    async def mark_seen(self, discussion_id: str, user_id: str) -> None:
        if (discussion_id, user_id) in self._follows:
            self._follows[(discussion_id, user_id)] = _now()

    async def following(self, user_id: str, *, limit: int, offset: int) -> list[tuple[Discussion, int]]:
        rows = []
        for (thread_id, follower), seen in self._follows.items():
            thread = self._threads.get(thread_id)
            if follower != user_id or thread is None or thread.status != "published":
                continue
            new = sum(1 for p in self._posts.values()
                      if p.discussion_id == thread_id and p.status == "published"
                      and p.author_id != user_id and p.created_at > seen)
            rows.append((await self._read_thread(thread, user_id), new))
        rows.sort(key=lambda r: r[0].last_activity_at, reverse=True)
        return rows[offset:offset + limit]

    # ── an author's recent history ────────────────────────────

    async def pending_count(self, author_id: str) -> int:
        return sum(1 for p in self._posts.values()
                   if p.author_id == author_id and p.status == "pending")

    async def posts_since(self, author_id: str, since: datetime) -> int:
        return sum(1 for p in self._posts.values()
                   if p.author_id == author_id and p.created_at >= since)

    async def blocks_since(self, author_id: str, since: datetime) -> list[datetime]:
        return sorted(p.blocked_at for p in self._posts.values()
                      if p.author_id == author_id and p.blocked_at and p.blocked_at >= since)

    # ── reader reports ────────────────────────────────────────

    async def add_report(self, post_id: str, user_id: str, reason: str, details: str) -> bool:
        if (post_id, user_id) in self._reports:
            return False
        self._reports[(post_id, user_id)] = False
        return True

    async def open_report_count(self, post_id: str) -> int:
        return sum(1 for (pid, _), resolved in self._reports.items()
                   if pid == post_id and not resolved)

    # ── moderation ────────────────────────────────────────────

    async def claim_next(self, lease: timedelta) -> tuple[Post, Discussion] | None:
        now = _now()
        due = [p for p in self._posts.values()
               if p.status == "pending" and self._next_attempt[p.id] <= now]
        if not due:
            return None
        due.sort(key=lambda p: (self._next_attempt[p.id], p.created_at))
        post = due[0]
        self._next_attempt[post.id] = now + lease
        self._posts[post.id] = replace(post, attempts=post.attempts + 1)
        return (await self._read_post(self._posts[post.id]),
                await self._read_thread(self._threads[post.discussion_id], None))

    async def queue(self, limit: int) -> list[tuple[Post, Discussion]]:
        rows = []
        for post in self._posts.values():
            read = await self._read_post(post)
            if post.status == "held" or (post.status == "published" and read.open_reports):
                rows.append(read)
        rows.sort(key=lambda p: (not (p.status == "held" and p.appeal is not None),
                                 p.status != "held", p.created_at))
        return [(p, await self._read_thread(self._threads[p.discussion_id], None))
                for p in rows[:limit]]

    async def decide(self, post_id: str, status: str, moderator_id: str, reason: str) -> Post | None:
        current = self._posts.get(post_id)
        if current is None:
            return None
        now = _now()
        moderation = dict(current.moderation)
        moderation["human"] = {"status": status, "reason": reason, "at": now.isoformat()}
        fields: dict = {"status": status, "decided_by": moderator_id, "moderation": moderation}
        if status == "blocked" and current.blocked_at is None:
            fields["blocked_at"] = now
        if status == "published":
            fields["blocked_at"] = None
        self._apply(post_id, fields)
        for key in self._reports:
            if key[0] == post_id:
                self._reports[key] = True
        self.log_lines.append({"action": f"discussion_post_{status}", "post_id": post_id,
                         "actor_id": moderator_id, "previous": current.status, "reason": reason})
        return await self.get_post(post_id)

    async def repeat_blockers(self, since: datetime, min_blocks: int) -> list[dict]:
        counts: dict[str, int] = {}
        for p in self._posts.values():
            if p.blocked_at and p.blocked_at >= since:
                counts[p.author_id] = counts.get(p.author_id, 0) + 1
        rows = [{"user_id": uid, "name": await self._name(uid), "blocks": n}
                for uid, n in counts.items() if n >= min_blocks]
        rows.sort(key=lambda r: (-r["blocks"], r["name"]))
        return rows

    # ── photos ────────────────────────────────────────────────

    async def add_photo(self, photo: Photo) -> Photo:
        stored = replace(photo, id=photo.id or str(uuid4()), created_at=_now())
        self._photos[stored.id] = stored
        return deepcopy(stored)

    async def get_photo(self, photo_id: str) -> Photo | None:
        photo = self._photos.get(photo_id)
        return deepcopy(photo) if photo else None

    async def photos_for(self, post_ids: list[str]) -> list[Photo]:
        rows = [deepcopy(p) for p in self._photos.values() if p.post_id in post_ids]
        return sorted(rows, key=lambda p: p.created_at)

    async def photo_count(self, post_id: str) -> int:
        return sum(1 for p in self._photos.values()
                   if p.post_id == post_id and p.status != "removed")

    async def photos_since(self, author_id: str, since: datetime) -> int:
        return sum(1 for p in self._photos.values()
                   if p.author_id == author_id and p.created_at >= since)

    async def update_photo(self, photo_id: str, **fields) -> Photo | None:
        photo = self._photos.get(photo_id)
        if photo is None:
            return None
        self._photos[photo_id] = replace(photo, **fields)
        return deepcopy(self._photos[photo_id])

    async def pending_photos(self, limit: int) -> list[Photo]:
        rows = sorted((p for p in self._photos.values() if p.status == "pending"),
                      key=lambda p: p.created_at)
        return [deepcopy(p) for p in rows[:limit]]

    async def log(self, action: str, actor_id: str, details: dict) -> None:
        self.log_lines.append({"action": action, "actor_id": actor_id, **details})
