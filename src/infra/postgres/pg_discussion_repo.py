"""Discussions in Postgres.

Reads are plain SQL: each one needs per-thread counts and the author's name,
and as correlated subqueries over indexed columns they stay one statement
per page instead of an ORM load followed by N count queries.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.discussion import Discussion, Photo, Post
from src.infra.postgres.models import (
    DiscussionFollowModel,
    DiscussionModel,
    DiscussionPhotoModel,
    DiscussionPostModel,
    DiscussionReportModel,
    DiscussionVoiceModel,
    ModerationLogModel,
)
from src.repositories.discussion_repository import DiscussionRepository

_EXCERPT = 280

# The columns every thread read returns. ``:viewer`` may be NULL, which
# makes ``voiced`` false and the "own thread" clauses match nothing.
_THREAD_COLUMNS = f"""
    d.id, d.entity_type, d.entity_id, d.entity_label, d.title, d.author_id,
    d.status, d.last_activity_at, d.created_at, u.name AS author_name,
    (SELECT count(*) FROM discussion_voices v WHERE v.discussion_id = d.id) AS voice_count,
    (SELECT count(*) FROM discussion_posts c
      WHERE c.discussion_id = d.id AND NOT c.is_opening AND c.status = 'published')
      AS comment_count,
    (SELECT left(o.body_md, {_EXCERPT}) FROM discussion_posts o
      WHERE o.discussion_id = d.id AND o.is_opening LIMIT 1) AS excerpt,
    EXISTS (SELECT 1 FROM discussion_voices v
             WHERE v.discussion_id = d.id AND v.user_id = CAST(:viewer AS uuid)) AS voiced
"""

_POST_COLUMNS = """
    p.id, p.discussion_id, p.author_id, p.body_md, p.is_opening, p.reply_to,
    p.status, p.moderation, p.attempts, p.blocked_at, p.decided_by, p.appeal,
    p.appealed_at, p.created_at, p.updated_at, u.name AS author_name,
    (SELECT count(*) FROM discussion_reports r
      WHERE r.post_id = p.id AND r.resolved_at IS NULL) AS open_reports
"""


def _thread(row) -> Discussion:
    m = row._mapping  # pylint: disable=protected-access
    return Discussion(
        id=str(m["id"]), entity_type=m["entity_type"], entity_id=m["entity_id"],
        entity_label=m["entity_label"], title=m["title"], author_id=str(m["author_id"]),
        status=m["status"], voice_count=m["voice_count"], comment_count=m["comment_count"],
        last_activity_at=m["last_activity_at"], created_at=m["created_at"],
        author_name=m["author_name"] or "", excerpt=m["excerpt"] or "", voiced=bool(m["voiced"]),
    )


def _post(row) -> Post:
    m = row._mapping  # pylint: disable=protected-access
    return Post(
        id=str(m["id"]), discussion_id=str(m["discussion_id"]), author_id=str(m["author_id"]),
        body_md=m["body_md"], is_opening=m["is_opening"],
        reply_to=str(m["reply_to"]) if m["reply_to"] else None,
        status=m["status"], moderation=dict(m["moderation"] or {}), attempts=m["attempts"],
        blocked_at=m["blocked_at"],
        decided_by=str(m["decided_by"]) if m["decided_by"] else None,
        appeal=m["appeal"], appealed_at=m["appealed_at"],
        created_at=m["created_at"], updated_at=m["updated_at"],
        author_name=m["author_name"] or "", open_reports=m["open_reports"],
    )


class PgDiscussionRepository(DiscussionRepository):  # pylint: disable=too-many-public-methods
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ── threads ───────────────────────────────────────────────

    async def create(self, discussion: Discussion, opening: Post) -> tuple[Discussion, Post]:
        now = datetime.now(timezone.utc)
        thread_id = discussion.id or str(uuid4())
        post_id = opening.id or str(uuid4())
        self._session.add(DiscussionModel(
            id=thread_id, entity_type=discussion.entity_type, entity_id=discussion.entity_id,
            entity_label=discussion.entity_label, title=discussion.title,
            author_id=discussion.author_id, status=opening.status,
            last_activity_at=now, created_at=now,
        ))
        await self._session.flush()
        self._session.add(DiscussionPostModel(
            id=post_id, discussion_id=thread_id, author_id=opening.author_id,
            body_md=opening.body_md, is_opening=True, status=opening.status,
            moderation={}, attempts=0, next_attempt_at=now, created_at=now, updated_at=now,
        ))
        await self._session.commit()
        thread = await self.get(thread_id, discussion.author_id)
        post = await self.get_post(post_id)
        if thread is None or post is None:
            raise RuntimeError(f"discussion {thread_id} vanished as it was written")
        return thread, post

    async def get(self, discussion_id: str, viewer_id: str | None = None) -> Discussion | None:
        result = await self._session.execute(
            text(f"SELECT {_THREAD_COLUMNS} FROM discussions d "
                 "JOIN users u ON u.id = d.author_id WHERE d.id = CAST(:id AS uuid)"),
            {"id": discussion_id, "viewer": viewer_id},
        )
        row = result.first()
        return _thread(row) if row else None

    # pylint: disable-next=too-many-arguments
    async def list_for_entity(
        self, entity_type: str, entity_id: str, *, viewer_id: str | None,
        sort: str, limit: int, offset: int,
    ) -> list[Discussion]:
        order = ("voice_count DESC, d.last_activity_at DESC" if sort == "voices"
                 else "d.last_activity_at DESC")
        result = await self._session.execute(
            text(f"SELECT {_THREAD_COLUMNS} FROM discussions d "
                 "JOIN users u ON u.id = d.author_id "
                 "WHERE d.entity_type = :et AND d.entity_id = :eid "
                 "AND (d.status = 'published' OR "
                 "     (d.author_id = CAST(:viewer AS uuid) AND d.status <> 'removed')) "
                 f"ORDER BY {order}, d.id LIMIT :limit OFFSET :offset"),
            {"et": entity_type, "eid": entity_id, "viewer": viewer_id,
             "limit": limit, "offset": offset},
        )
        return [_thread(r) for r in result]

    async def list_recent(self, *, limit: int, offset: int) -> list[Discussion]:
        result = await self._session.execute(
            text(f"SELECT {_THREAD_COLUMNS} FROM discussions d "
                 "JOIN users u ON u.id = d.author_id WHERE d.status = 'published' "
                 "ORDER BY d.last_activity_at DESC, d.id LIMIT :limit OFFSET :offset"),
            {"viewer": None, "limit": limit, "offset": offset},
        )
        return [_thread(r) for r in result]

    async def counts(self, entity_type: str, entity_ids: list[str]) -> dict[str, int]:
        if not entity_ids:
            return {}
        result = await self._session.execute(
            text("SELECT entity_id, count(*) AS n FROM discussions "
                 "WHERE entity_type = :et AND entity_id = ANY(:ids) AND status = 'published' "
                 "GROUP BY entity_id"),
            {"et": entity_type, "ids": list(entity_ids)},
        )
        return {r.entity_id: r.n for r in result}

    # ── posts ─────────────────────────────────────────────────

    async def add_post(self, post: Post) -> Post:
        now = datetime.now(timezone.utc)
        post_id = post.id or str(uuid4())
        self._session.add(DiscussionPostModel(
            id=post_id, discussion_id=post.discussion_id, author_id=post.author_id,
            body_md=post.body_md, is_opening=False, reply_to=post.reply_to,
            status=post.status, moderation={}, attempts=0, next_attempt_at=now,
            created_at=now, updated_at=now,
        ))
        await self._session.commit()
        stored = await self.get_post(post_id)
        if stored is None:
            raise RuntimeError(f"post {post_id} vanished as it was written")
        return stored

    async def get_post(self, post_id: str) -> Post | None:
        result = await self._session.execute(
            text(f"SELECT {_POST_COLUMNS} FROM discussion_posts p "
                 "JOIN users u ON u.id = p.author_id WHERE p.id = CAST(:id AS uuid)"),
            {"id": post_id},
        )
        row = result.first()
        return _post(row) if row else None

    async def posts(self, discussion_id: str) -> list[Post]:
        result = await self._session.execute(
            text(f"SELECT {_POST_COLUMNS} FROM discussion_posts p "
                 "JOIN users u ON u.id = p.author_id "
                 "WHERE p.discussion_id = CAST(:id AS uuid) ORDER BY p.created_at, p.id"),
            {"id": discussion_id},
        )
        return [_post(r) for r in result]

    async def update_post(self, post_id: str, **fields) -> Post | None:
        await self._apply(post_id, fields)
        await self._session.commit()
        return await self.get_post(post_id)

    async def _apply(self, post_id: str, fields: dict) -> DiscussionPostModel | None:
        row = (await self._session.execute(
            select(DiscussionPostModel).where(DiscussionPostModel.id == post_id)
        )).scalar_one_or_none()
        if row is None:
            return None
        for name, value in fields.items():
            setattr(row, name, value)
        row.updated_at = datetime.now(timezone.utc)
        status = fields.get("status")
        if status is not None:
            changes: dict = {}
            if row.is_opening:
                changes["status"] = status
            if status == "published":
                changes["last_activity_at"] = datetime.now(timezone.utc)
            if changes:
                await self._session.execute(
                    update(DiscussionModel)
                    .where(DiscussionModel.id == row.discussion_id).values(**changes)
                )
        return row

    # ── voices ────────────────────────────────────────────────

    async def set_voice(self, discussion_id: str, user_id: str, on: bool) -> None:
        if on:
            await self._session.execute(
                pg_insert(DiscussionVoiceModel)
                .values(discussion_id=discussion_id, user_id=user_id)
                .on_conflict_do_nothing()
            )
        else:
            await self._session.execute(
                text("DELETE FROM discussion_voices "
                     "WHERE discussion_id = CAST(:d AS uuid) AND user_id = CAST(:u AS uuid)"),
                {"d": discussion_id, "u": user_id},
            )
        await self._session.commit()

    # ── following ─────────────────────────────────────────────

    async def set_follow(self, discussion_id: str, user_id: str, on: bool) -> None:
        if on:
            await self._session.execute(
                pg_insert(DiscussionFollowModel)
                .values(discussion_id=discussion_id, user_id=user_id)
                .on_conflict_do_nothing()
            )
        else:
            await self._session.execute(
                text("DELETE FROM discussion_follows "
                     "WHERE discussion_id = CAST(:d AS uuid) AND user_id = CAST(:u AS uuid)"),
                {"d": discussion_id, "u": user_id},
            )
        await self._session.commit()

    async def is_following(self, discussion_id: str, user_id: str) -> bool:
        result = await self._session.execute(
            text("SELECT 1 FROM discussion_follows "
                 "WHERE discussion_id = CAST(:d AS uuid) AND user_id = CAST(:u AS uuid)"),
            {"d": discussion_id, "u": user_id},
        )
        return result.first() is not None

    async def followers(self, discussion_id: str) -> list[str]:
        result = await self._session.execute(
            text("SELECT user_id::text FROM discussion_follows "
                 "WHERE discussion_id = CAST(:d AS uuid)"),
            {"d": discussion_id},
        )
        return [r[0] for r in result]

    async def mark_seen(self, discussion_id: str, user_id: str) -> None:
        await self._session.execute(
            text("UPDATE discussion_follows SET last_seen_at = now() "
                 "WHERE discussion_id = CAST(:d AS uuid) AND user_id = CAST(:u AS uuid)"),
            {"d": discussion_id, "u": user_id},
        )
        await self._session.commit()

    async def following(self, user_id: str, *, limit: int, offset: int) -> list[tuple[Discussion, int]]:
        result = await self._session.execute(
            text(f"SELECT {_THREAD_COLUMNS}, "
                 "  (SELECT count(*) FROM discussion_posts n "
                 "    WHERE n.discussion_id = d.id AND n.status = 'published' "
                 "      AND n.author_id <> CAST(:viewer AS uuid) "
                 "      AND n.created_at > f.last_seen_at) AS new_posts "
                 "FROM discussion_follows f "
                 "JOIN discussions d ON d.id = f.discussion_id "
                 "JOIN users u ON u.id = d.author_id "
                 "WHERE f.user_id = CAST(:viewer AS uuid) AND d.status = 'published' "
                 "ORDER BY d.last_activity_at DESC, d.id LIMIT :limit OFFSET :offset"),
            {"viewer": user_id, "limit": limit, "offset": offset},
        )
        return [(_thread(r), r.new_posts) for r in result]

    # ── an author's recent history ────────────────────────────

    async def pending_count(self, author_id: str) -> int:
        result = await self._session.execute(
            text("SELECT count(*) FROM discussion_posts "
                 "WHERE author_id = CAST(:a AS uuid) AND status = 'pending'"),
            {"a": author_id},
        )
        return result.scalar_one()

    async def posts_since(self, author_id: str, since: datetime) -> int:
        result = await self._session.execute(
            text("SELECT count(*) FROM discussion_posts "
                 "WHERE author_id = CAST(:a AS uuid) AND created_at >= :since"),
            {"a": author_id, "since": since},
        )
        return result.scalar_one()

    async def blocks_since(self, author_id: str, since: datetime) -> list[datetime]:
        result = await self._session.execute(
            text("SELECT blocked_at FROM discussion_posts "
                 "WHERE author_id = CAST(:a AS uuid) AND blocked_at >= :since "
                 "ORDER BY blocked_at"),
            {"a": author_id, "since": since},
        )
        return [r.blocked_at for r in result]

    # ── reader reports ────────────────────────────────────────

    async def add_report(self, post_id: str, user_id: str, reason: str, details: str) -> bool:
        result = await self._session.execute(
            pg_insert(DiscussionReportModel)
            .values(post_id=post_id, user_id=user_id, reason=reason, details=details)
            .on_conflict_do_nothing()
            .returning(DiscussionReportModel.post_id)
        )
        added = result.first() is not None
        await self._session.commit()
        return added

    async def open_report_count(self, post_id: str) -> int:
        result = await self._session.execute(
            text("SELECT count(*) FROM discussion_reports "
                 "WHERE post_id = CAST(:p AS uuid) AND resolved_at IS NULL"),
            {"p": post_id},
        )
        return result.scalar_one()

    # ── moderation ────────────────────────────────────────────

    async def claim_next(self, lease: timedelta) -> tuple[Post, Discussion] | None:
        result = await self._session.execute(
            text("UPDATE discussion_posts "
                 "SET attempts = attempts + 1, "
                 "    next_attempt_at = now() + make_interval(secs => :lease) "
                 "WHERE id = (SELECT id FROM discussion_posts "
                 "            WHERE status = 'pending' AND next_attempt_at <= now() "
                 "            ORDER BY next_attempt_at, created_at "
                 "            LIMIT 1 FOR UPDATE SKIP LOCKED) "
                 "RETURNING id, discussion_id"),
            {"lease": lease.total_seconds()},
        )
        claimed = result.first()
        await self._session.commit()
        if claimed is None:
            return None
        post = await self.get_post(str(claimed.id))
        thread = await self.get(str(claimed.discussion_id))
        if post is None or thread is None:
            return None
        return post, thread

    async def queue(self, limit: int) -> list[tuple[Post, Discussion]]:
        result = await self._session.execute(
            text(f"SELECT {_POST_COLUMNS} FROM discussion_posts p "
                 "JOIN users u ON u.id = p.author_id "
                 "WHERE p.status = 'held' OR (p.status = 'published' AND EXISTS ("
                 "  SELECT 1 FROM discussion_reports r "
                 "  WHERE r.post_id = p.id AND r.resolved_at IS NULL)) "
                 "ORDER BY (p.status = 'held' AND p.appeal IS NOT NULL) DESC, "
                 "         (p.status = 'held') DESC, p.created_at "
                 "LIMIT :limit"),
            {"limit": limit},
        )
        posts = [_post(r) for r in result]
        threads: dict[str, Discussion] = {}
        for post in posts:
            if post.discussion_id not in threads:
                thread = await self.get(post.discussion_id)
                if thread is not None:
                    threads[post.discussion_id] = thread
        return [(p, threads[p.discussion_id]) for p in posts if p.discussion_id in threads]

    async def decide(self, post_id: str, status: str, moderator_id: str, reason: str) -> Post | None:
        current = await self.get_post(post_id)
        if current is None:
            return None
        now = datetime.now(timezone.utc)
        moderation = dict(current.moderation)
        moderation["human"] = {"status": status, "reason": reason, "at": now.isoformat()}
        fields: dict = {"status": status, "decided_by": moderator_id, "moderation": moderation}
        if status == "blocked" and current.blocked_at is None:
            fields["blocked_at"] = now
        if status == "published":
            # Overturned: the block no longer counts against the author.
            fields["blocked_at"] = None
        await self._apply(post_id, fields)
        await self._session.execute(
            text("UPDATE discussion_reports SET resolved_at = now() "
                 "WHERE post_id = CAST(:p AS uuid) AND resolved_at IS NULL"),
            {"p": post_id},
        )
        self._session.add(ModerationLogModel(
            action=f"discussion_post_{status}",
            details={"post_id": post_id, "discussion_id": current.discussion_id,
                     "author_id": current.author_id, "previous": current.status,
                     "reason": reason},
            actor_id=moderator_id,
        ))
        await self._session.commit()
        return await self.get_post(post_id)

    async def repeat_blockers(self, since: datetime, min_blocks: int) -> list[dict]:
        result = await self._session.execute(
            text("SELECT p.author_id, u.name, count(*) AS blocks "
                 "FROM discussion_posts p JOIN users u ON u.id = p.author_id "
                 "WHERE p.blocked_at >= :since GROUP BY p.author_id, u.name "
                 "HAVING count(*) >= :n ORDER BY blocks DESC, u.name"),
            {"since": since, "n": min_blocks},
        )
        return [{"user_id": str(r.author_id), "name": r.name, "blocks": r.blocks} for r in result]

    # ── photos ────────────────────────────────────────────────

    @staticmethod
    def _photo(row: DiscussionPhotoModel) -> Photo:
        return Photo(
            id=str(row.id), post_id=str(row.post_id), author_id=str(row.author_id),
            storage_key=row.storage_key, content_type=row.content_type, bytes=row.bytes,
            caption=row.caption, status=row.status,
            decided_by=str(row.decided_by) if row.decided_by else None,
            decided_at=row.decided_at, reason=row.reason, created_at=row.created_at,
        )

    async def add_photo(self, photo: Photo) -> Photo:
        row = DiscussionPhotoModel(
            id=photo.id or str(uuid4()), post_id=photo.post_id, author_id=photo.author_id,
            storage_key=photo.storage_key, content_type=photo.content_type, bytes=photo.bytes,
            caption=photo.caption, status=photo.status, reason="",
            created_at=datetime.now(timezone.utc),
        )
        self._session.add(row)
        await self._session.commit()
        return self._photo(row)

    async def get_photo(self, photo_id: str) -> Photo | None:
        row = (await self._session.execute(
            select(DiscussionPhotoModel).where(DiscussionPhotoModel.id == photo_id)
        )).scalar_one_or_none()
        return self._photo(row) if row else None

    async def photos_for(self, post_ids: list[str]) -> list[Photo]:
        if not post_ids:
            return []
        rows = (await self._session.execute(
            select(DiscussionPhotoModel)
            .where(DiscussionPhotoModel.post_id.in_(post_ids))
            .order_by(DiscussionPhotoModel.created_at, DiscussionPhotoModel.id)
        )).scalars().all()
        return [self._photo(r) for r in rows]

    async def photo_count(self, post_id: str) -> int:
        result = await self._session.execute(
            text("SELECT count(*) FROM discussion_photos "
                 "WHERE post_id = CAST(:p AS uuid) AND status <> 'removed'"),
            {"p": post_id},
        )
        return result.scalar_one()

    async def photos_since(self, author_id: str, since: datetime) -> int:
        result = await self._session.execute(
            text("SELECT count(*) FROM discussion_photos "
                 "WHERE author_id = CAST(:a AS uuid) AND created_at >= :since"),
            {"a": author_id, "since": since},
        )
        return result.scalar_one()

    async def update_photo(self, photo_id: str, **fields) -> Photo | None:
        row = (await self._session.execute(
            select(DiscussionPhotoModel).where(DiscussionPhotoModel.id == photo_id)
        )).scalar_one_or_none()
        if row is None:
            return None
        for name, value in fields.items():
            setattr(row, name, value)
        await self._session.commit()
        return self._photo(row)

    async def pending_photos(self, limit: int) -> list[Photo]:
        rows = (await self._session.execute(
            select(DiscussionPhotoModel)
            .where(DiscussionPhotoModel.status == "pending")
            .order_by(DiscussionPhotoModel.created_at)
            .limit(limit)
        )).scalars().all()
        return [self._photo(r) for r in rows]

    async def log(self, action: str, actor_id: str, details: dict) -> None:
        self._session.add(ModerationLogModel(action=action, details=details, actor_id=actor_id))
        await self._session.commit()
