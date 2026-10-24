"""Storage for discussions. Policy-blind: DiscussionService decides who may
do what, this only reads and writes."""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timedelta

from src.domain.discussion import Discussion, Photo, Post


class DiscussionRepository(ABC):  # pylint: disable=too-many-public-methods
    # ── threads ───────────────────────────────────────────────

    @abstractmethod
    async def create(self, discussion: Discussion, opening: Post) -> tuple[Discussion, Post]:
        """Store a thread and its opening post together."""

    @abstractmethod
    async def get(self, discussion_id: str, viewer_id: str | None = None) -> Discussion | None:
        """One thread with its counts, its author's name and, for a viewer,
        whether they gave it a voice."""

    @abstractmethod
    # pylint: disable-next=too-many-arguments
    async def list_for_entity(
        self, entity_type: str, entity_id: str, *, viewer_id: str | None,
        sort: str, limit: int, offset: int,
    ) -> list[Discussion]:
        """Published threads on one entity, plus the viewer's own threads in
        any status but removed. ``sort`` is ``voices`` or ``recent``."""

    @abstractmethod
    async def list_recent(self, *, limit: int, offset: int) -> list[Discussion]:
        """Published threads anywhere, most recently active first."""

    @abstractmethod
    async def counts(self, entity_type: str, entity_ids: list[str]) -> dict[str, int]:
        """Published threads per entity, for the ids that have any."""

    # ── posts ─────────────────────────────────────────────────

    @abstractmethod
    async def add_post(self, post: Post) -> Post: ...

    @abstractmethod
    async def get_post(self, post_id: str) -> Post | None: ...

    @abstractmethod
    async def posts(self, discussion_id: str) -> list[Post]:
        """Every post in a thread, any status, oldest first."""

    @abstractmethod
    async def update_post(self, post_id: str, **fields) -> Post | None:
        """Change a post. A new ``status`` on an opening post becomes the
        thread's status too, and a post becoming published marks the thread
        active now."""

    # ── voices ────────────────────────────────────────────────

    @abstractmethod
    async def set_voice(self, discussion_id: str, user_id: str, on: bool) -> None: ...

    # ── following ─────────────────────────────────────────────

    @abstractmethod
    async def set_follow(self, discussion_id: str, user_id: str, on: bool) -> None: ...

    @abstractmethod
    async def is_following(self, discussion_id: str, user_id: str) -> bool: ...

    @abstractmethod
    async def followers(self, discussion_id: str) -> list[str]:
        """Who follows a discussion: the people its notifications go to."""

    @abstractmethod
    async def mark_seen(self, discussion_id: str, user_id: str) -> None:
        """The reader opened the discussion now (no-op unless following)."""

    @abstractmethod
    async def following(self, user_id: str, *, limit: int, offset: int) -> list[tuple[Discussion, int]]:
        """Published discussions the reader follows, most recently active
        first, each with the number of published posts by others since the
        reader last opened it."""

    # ── an author's recent history ────────────────────────────

    @abstractmethod
    async def pending_count(self, author_id: str) -> int: ...

    @abstractmethod
    async def posts_since(self, author_id: str, since: datetime) -> int: ...

    @abstractmethod
    async def blocks_since(self, author_id: str, since: datetime) -> list[datetime]:
        """When each of the author's posts blocked since ``since`` was
        blocked — a block a moderator later overturned does not count."""

    # ── reader reports ────────────────────────────────────────

    @abstractmethod
    async def add_report(self, post_id: str, user_id: str, reason: str, details: str) -> bool:
        """False when this reader had already reported this post."""

    @abstractmethod
    async def open_report_count(self, post_id: str) -> int: ...

    # ── moderation ────────────────────────────────────────────

    @abstractmethod
    async def claim_next(self, lease: timedelta) -> tuple[Post, Discussion] | None:
        """Take the oldest pending post that is due, and hide it from other
        workers for ``lease``. A worker that dies mid-check leaves the post
        to be taken again when the lease runs out."""

    @abstractmethod
    async def queue(self, limit: int) -> list[tuple[Post, Discussion]]:
        """What a moderator should look at: held posts (appeals first), then
        published posts with open reports."""

    @abstractmethod
    async def decide(self, post_id: str, status: str, moderator_id: str, reason: str) -> Post | None:
        """A moderator's decision: set the status, close the post's reports
        and write the moderation log, in one transaction."""

    @abstractmethod
    async def repeat_blockers(self, since: datetime, min_blocks: int) -> list[dict]:
        """Authors with at least ``min_blocks`` blocked posts since ``since``:
        ``[{user_id, name, blocks}]``, most first."""

    # ── photos ────────────────────────────────────────────────

    @abstractmethod
    async def add_photo(self, photo: Photo) -> Photo: ...

    @abstractmethod
    async def get_photo(self, photo_id: str) -> Photo | None: ...

    @abstractmethod
    async def photos_for(self, post_ids: list[str]) -> list[Photo]:
        """Every photo on these posts, any status, oldest first."""

    @abstractmethod
    async def photo_count(self, post_id: str) -> int:
        """Photos on a post that have not been removed."""

    @abstractmethod
    async def photos_since(self, author_id: str, since: datetime) -> int: ...

    @abstractmethod
    async def update_photo(self, photo_id: str, **fields) -> Photo | None: ...

    @abstractmethod
    async def pending_photos(self, limit: int) -> list[Photo]:
        """Photos waiting for a moderator, oldest first."""

    @abstractmethod
    async def log(self, action: str, actor_id: str, details: dict) -> None:
        """A line in the moderation log."""


#: How long a claimed post stays hidden from other workers.
DEFAULT_LEASE = timedelta(minutes=3)
