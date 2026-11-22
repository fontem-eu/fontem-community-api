"""Photos on discussion posts: the works on a contract, a site, a document.

The moderation model reads text only, so a photo is never published on a
model's word: every one waits for a moderator. Until then its author and the
moderators see it, marked as waiting; once approved, everyone who can read
the post sees it.

What a photo may show is set out where it is uploaded: works, places and
documents — not people. Faces, licence plates and private homes are reasons
to reject one, and the re-encode in file_security strips EXIF, so a phone's
GPS position never reaches the bucket.

Kept apart from DiscussionService because it needs object storage, and the
moderation worker, which builds a DiscussionService on every step, has no
storage credentials and no reason to.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable

from src.domain.discussion import (
    MAX_CAPTION, MAX_PHOTOS_PER_DAY, MAX_PHOTOS_PER_POST, Photo,
)
from src.infra.minio_client import MinioStorage
from src.repositories.discussion_repository import DiscussionRepository
from src.services.authz import Action, AuthorizationService
from src.services.discussion_service import NO_POST
from src.services.exceptions import InvalidInput, NotFound, PermissionDenied, TooSoon
from src.services.file_security import ALLOWED_RASTER_MIMES, scan_and_sanitise

#: Posts a photo can be added to: anything its author still has, but not a
#: post that was blocked or removed.
_OPEN_POST = ("pending", "published", "held")
PHOTO_DECISIONS = {"approve": "approved", "reject": "rejected", "remove": "removed"}
NO_PHOTO = "no such photo"


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


class DiscussionPhotoService:
    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def __init__(
        self,
        repo: DiscussionRepository,
        authz: AuthorizationService,
        storage: MinioStorage,
        clamd_client=None,
        clock: Callable[[], datetime] | None = None,
        *,
        max_per_day: int = MAX_PHOTOS_PER_DAY,
    ) -> None:
        self._repo = repo
        self._authz = authz
        self._storage = storage
        self._clamd = clamd_client
        self._max_per_day = max_per_day
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def view(self, photo: Photo, *, moderator: bool = False) -> dict:
        out = {
            "id": photo.id, "post_id": photo.post_id, "url": self._storage.presigned_get_url(photo.storage_key),
            "caption": photo.caption, "status": photo.status, "created_at": _iso(photo.created_at),
        }
        if photo.status == "rejected":
            out["reason"] = photo.reason
        if moderator:
            out["author_id"] = photo.author_id
            out["bytes"] = photo.bytes
        return out

    async def _principal_moderator(self, user_id: str | None):
        principal = await self._authz.principal(user_id) if user_id else None
        return principal, self._authz.can_do(principal, Action.DISCUSSIONS_MODERATE)

    async def attach(self, thread: dict, viewer_id: str | None) -> dict:
        """Put each post's photos on a thread as DiscussionService.thread
        returned it: approved ones for everyone, the rest for their author
        and the moderators."""
        _principal, moderator = await self._principal_moderator(viewer_id)
        posts = thread.get("posts") or []
        by_post: dict[str, list[dict]] = {p["id"]: [] for p in posts}
        for photo in await self._repo.photos_for(list(by_post)):
            own = viewer_id is not None and photo.author_id == viewer_id
            if photo.status == "removed":
                continue
            if photo.status == "approved" or own or moderator:
                by_post[photo.post_id].append(self.view(photo, moderator=moderator))
        for post in posts:
            post["photos"] = by_post.get(post["id"], [])
        return thread

    async def upload(self, user_id: str, post_id: str, raw: bytes, caption: str = "") -> dict:
        principal = await self._authz.principal(user_id)
        await self._authz.require(principal, Action.DISCUSSIONS_POST)
        try:
            uuid.UUID(post_id)
        except ValueError as exc:
            raise NotFound(NO_POST) from exc
        post = await self._repo.get_post(post_id)
        if post is None or post.author_id != user_id:
            raise NotFound(NO_POST)
        if post.status not in _OPEN_POST:
            raise InvalidInput("photos can only be added to a post that is still up", code="photo_post_removed")
        caption = (caption or "").strip()
        if len(caption) > MAX_CAPTION:
            raise InvalidInput(f"the caption is longer than {MAX_CAPTION} characters",
                               code="caption_too_long", params={"max": MAX_CAPTION})
        if await self._repo.photo_count(post.id) >= MAX_PHOTOS_PER_POST:
            raise InvalidInput(f"a post can carry at most {MAX_PHOTOS_PER_POST} photos",
                               code="too_many_photos", params={"max": MAX_PHOTOS_PER_POST})
        since = self._clock() - timedelta(days=1)
        if await self._repo.photos_since(user_id, since) >= self._max_per_day:
            raise TooSoon("you have added many photos today; try again tomorrow", code="photos_daily_limit",
                          payload={"reason": "photos_daily"}, retry_after=3600)
        cleaned = scan_and_sanitise(raw, clamd_client=self._clamd)
        if cleaned.content_type not in ALLOWED_RASTER_MIMES:
            raise InvalidInput("a photo must be a JPEG, PNG or WebP image", code="photo_type")
        key = self._storage.upload(f"discussions/{post.discussion_id}", cleaned.data,
                                   cleaned.content_type)
        photo = await self._repo.add_photo(Photo(
            post_id=post.id, author_id=user_id, storage_key=key,
            content_type=cleaned.content_type, bytes=len(cleaned.data),
            caption=caption, status="pending",
        ))
        return self.view(photo)

    async def remove(self, user_id: str, photo_id: str) -> dict:
        principal, moderator = await self._principal_moderator(user_id)
        if principal is None:
            raise PermissionDenied("sign in to remove a photo", code="sign_in_required")
        photo = await self._photo(photo_id)
        if photo.author_id != user_id and not moderator:
            raise PermissionDenied("only the author or a moderator can remove a photo", code="author_or_moderator_only")
        return await self._decide(photo, "removed", user_id, "")

    async def decide(self, user_id: str, photo_id: str, decision: str, reason: str = "") -> dict:
        principal = await self._authz.principal(user_id)
        await self._authz.require(principal, Action.DISCUSSIONS_MODERATE)
        if decision not in PHOTO_DECISIONS:
            raise InvalidInput(f"unknown decision {decision!r}")
        photo = await self._photo(photo_id)
        return await self._decide(photo, PHOTO_DECISIONS[decision], user_id,
                                  (reason or "").strip()[:500])

    async def _decide(self, photo: Photo, status: str, actor_id: str, reason: str) -> dict:
        updated = await self._repo.update_photo(
            photo.id, status=status, decided_by=actor_id, decided_at=self._clock(), reason=reason,
        )
        if status == "removed":
            # The object goes too: a removed photo is never shown again, and
            # keeping the bytes would keep someone's picture for no reason.
            self._storage.delete_prefix(photo.storage_key)
        if actor_id != photo.author_id:
            await self._repo.log(f"discussion_photo_{status}", actor_id, {
                "photo_id": photo.id, "post_id": photo.post_id,
                "author_id": photo.author_id, "previous": photo.status, "reason": reason,
            })
        return self.view(updated or photo, moderator=True)

    async def queue(self, user_id: str, limit: int = 50) -> list[dict]:
        principal = await self._authz.principal(user_id)
        await self._authz.require(principal, Action.DISCUSSIONS_MODERATE)
        out = []
        for photo in await self._repo.pending_photos(limit):
            post = await self._repo.get_post(photo.post_id)
            thread = await self._repo.get(post.discussion_id) if post else None
            if post is None or thread is None:
                continue
            out.append({
                "photo": self.view(photo, moderator=True),
                "post": {"id": post.id, "status": post.status, "body": post.body_md,
                         "author": {"id": post.author_id, "name": post.author_name}},
                "discussion": {"id": thread.id, "title": thread.title,
                               "entity_type": thread.entity_type, "entity_id": thread.entity_id,
                               "entity_label": thread.entity_label},
            })
        return out

    async def _photo(self, photo_id: str) -> Photo:
        try:
            uuid.UUID(photo_id)
        except ValueError as exc:
            raise NotFound(NO_PHOTO) from exc
        photo = await self._repo.get_photo(photo_id)
        if photo is None or photo.status == "removed":
            raise NotFound(NO_PHOTO)
        return photo
