"""Discussions: who may post, who sees what, and what happens to a post.

Every post starts ``pending`` and is read by the moderation model
(ModerationWorker) before anyone but its author sees it. What the model says
decides the next step: ok publishes, review holds it for a moderator, block
rejects it and tells the author why. A blocked author may appeal once, which
puts the post in front of a moderator.

The model runs on a GPU the assistant also needs, so posting is limited in
ways that bound the work any one account can create:

* a ladder of cooldowns after a block — 15 minutes, then 2 hours, then a day
  — counted over the last week, so persistent abuse waits longer each time
  and an author with one bad moment is back within the quarter hour;
* at most MAX_PENDING posts waiting for a check at once;
* at most MAX_POSTS_PER_HOUR posts an hour.

Readers can report a published post; REPORTS_TO_HOLD reports from different
people take it down until a moderator has looked.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable

from src.domain.discussion import ENTITY_TYPES, MAX_APPEAL, MAX_BODY, MAX_TITLE, Discussion, Post
from src.repositories.discussion_repository import DiscussionRepository
from src.repositories.report_repository import ReportRepository
from src.services.authz import Action, AuthorizationService
from src.services.discussion_moderation import ModerationResult
from src.services.entity_directory import EntityDirectory
from src.services.exceptions import Conflict, InvalidInput, NotFound, PermissionDenied, TooSoon

COOLDOWNS = (timedelta(minutes=15), timedelta(hours=2), timedelta(hours=24))
STRIKE_WINDOW = timedelta(days=7)
MAX_PENDING = 3
MAX_POSTS_PER_HOUR = 20
REPORTS_TO_HOLD = 3
#: Failed checks before a post goes to a person instead.
MAX_ATTEMPTS = 3
#: Blocks within STRIKE_WINDOW that put an author on the moderators' list.
REPEAT_BLOCKS = 3
MIN_TITLE = 3

REPORT_REASONS = ("insult", "harassment", "hate", "spam", "personal_data",
                  "misinformation", "off_topic", "other")
SORTS = ("voices", "recent")
DECISIONS = {"publish": "published", "block": "blocked", "remove": "removed"}
_VERDICT_STATUS = {"ok": "published", "review": "held", "block": "blocked"}
NO_DISCUSSION = "no such discussion"
NO_POST = "no such post"

# A story's discussions are seen by whoever may see the story: anonymous
# readers only the openly public ones, signed-in readers the login-walled
# ones too. Private and group stories take no discussions at all.
logger = logging.getLogger(__name__)

_STORY_ANON = {"public_open"}
_STORY_AUTH = {"public_open", "public_auth"}


def cooldown_until(blocks: list[datetime]) -> datetime | None:
    """When an author whose posts were blocked at ``blocks`` may post again."""
    if not blocks:
        return None
    return max(blocks) + COOLDOWNS[min(len(blocks), len(COOLDOWNS)) - 1]


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _text(value: str, *, low: int, high: int, what: str) -> str:
    cleaned = (value or "").strip()
    if len(cleaned) < low:
        raise InvalidInput(f"the {what} is too short", code=f"{what}_too_short")
    if len(cleaned) > high:
        raise InvalidInput(f"the {what} is longer than {high} characters",
                           code=f"{what}_too_long", params={"max": high})
    return cleaned


def _post_view(post: Post, *, viewer_id: str | None, moderator: bool) -> dict:
    own = viewer_id is not None and post.author_id == viewer_id
    view = {
        "id": post.id, "discussion_id": post.discussion_id,
        "author": {"id": post.author_id, "name": post.author_name},
        "body": post.body_md, "is_opening": post.is_opening, "reply_to": post.reply_to,
        "status": post.status, "created_at": _iso(post.created_at), "mine": own,
    }
    if (own or moderator) and post.status in ("blocked", "held"):
        human = post.moderation.get("human") or {}
        view["moderation"] = {
            "categories": post.moderation.get("categories") or [],
            "reason": human.get("reason") or post.moderation.get("reason") or "",
            "by_moderator": bool(human),
        }
        view["appealed"] = post.appeal is not None
        view["can_appeal"] = own and post.status == "blocked" and post.appeal is None
    if moderator:
        view["review"] = {
            "check": {k: post.moderation.get(k) for k in
                      ("verdict", "categories", "reason", "model", "ms", "error")},
            "attempts": post.attempts, "appeal": post.appeal,
            "open_reports": post.open_reports, "blocked_at": _iso(post.blocked_at),
        }
    return view


def _thread_view(thread: Discussion, *, viewer_id: str | None) -> dict:
    return {
        "id": thread.id, "entity_type": thread.entity_type, "entity_id": thread.entity_id,
        "entity_label": thread.entity_label, "title": thread.title,
        "author": {"id": thread.author_id, "name": thread.author_name},
        "status": thread.status, "voices": thread.voice_count, "voiced": thread.voiced,
        "comments": thread.comment_count, "excerpt": thread.excerpt,
        "last_activity_at": _iso(thread.last_activity_at), "created_at": _iso(thread.created_at),
        "mine": viewer_id is not None and thread.author_id == viewer_id,
    }


class DiscussionService:  # pylint: disable=too-many-public-methods,too-many-instance-attributes
    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def __init__(
        self,
        repo: DiscussionRepository,
        reports: ReportRepository,
        authz: AuthorizationService,
        entities: EntityDirectory,
        clock: Callable[[], datetime] | None = None,
        notifications=None,
        achievements=None,
        *,
        max_posts_per_hour: int = MAX_POSTS_PER_HOUR,
    ) -> None:
        self._repo = repo
        self._reports = reports
        self._max_posts_per_hour = max_posts_per_hour
        self._authz = authz
        self._entities = entities
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        # The bell (NotificationService). A post is announced when it becomes
        # public and withdrawn when it stops being: see _went_public/_went_private.
        self._notifications = notifications
        # AchievementService: a first public post is a badge.
        self._achievements = achievements

    async def _went_public(self, post: Post | None) -> None:
        """Tell the people who follow the thread (or own the story) about a post
        that just became readable. Best-effort: a failed notification must not
        undo a moderation decision that has already been stored."""
        if post is None or post.status != "published":
            return
        if self._achievements is not None:
            await self._achievements.award(post.author_id, "first_post", post.id)
        if self._notifications is None:
            return
        try:
            await self._notifications.post_published(post)
        except Exception:  # pylint: disable=broad-except
            logger.warning("discussions: notifying about post %s failed", post.id, exc_info=True)

    async def _went_private(self, post: Post | None) -> None:
        if self._notifications is None or post is None:
            return
        try:
            await self._notifications.post_withdrawn(post)
        except Exception:  # pylint: disable=broad-except
            logger.warning("discussions: withdrawing post %s failed", post.id, exc_info=True)

    # ── who may post ─────────────────────────────────────────

    async def posting_status(self, user_id: str) -> dict:
        now = self._clock()
        blocks = await self._repo.blocks_since(user_id, now - STRIKE_WINDOW)
        until = cooldown_until(blocks)
        if until is not None and until <= now:
            until = None
        pending = await self._repo.pending_count(user_id)
        recent = await self._repo.posts_since(user_id, now - timedelta(hours=1))
        reason = None
        if until is not None:
            reason = "cooldown"
        elif pending >= MAX_PENDING:
            reason = "pending"
        elif recent >= self._max_posts_per_hour:
            reason = "hourly"
        return {"can_post": reason is None, "reason": reason, "cooldown_until": _iso(until),
                "pending": pending, "max_pending": MAX_PENDING, "strikes": len(blocks)}

    async def _require_can_post(self, user_id: str) -> None:
        status = await self.posting_status(user_id)
        if status["can_post"]:
            return
        wait = 60
        if status["reason"] == "cooldown":
            until = datetime.fromisoformat(status["cooldown_until"])
            wait = int((until - self._clock()).total_seconds())
            message, code = "you can post again after a pause", "post_cooldown"
        elif status["reason"] == "pending":
            message, code = "wait until your posts have been checked", "posts_pending"
        else:
            message, code = "you have posted a lot this hour; try again later", "posts_hourly_limit"
            wait = 600
        raise TooSoon(message, payload=status, retry_after=wait, code=code)

    async def _principal(self, user_id: str | None):
        return await self._authz.principal(user_id) if user_id else None

    def _moderator(self, principal) -> bool:
        return self._authz.can_do(principal, Action.DISCUSSIONS_MODERATE)

    # ── what a discussion is about ───────────────────────────

    async def _story_visible(self, story_id: str, viewer_id: str | None):
        try:
            uuid.UUID(story_id)
        except ValueError as exc:
            raise NotFound("no such story") from exc
        story = await self._reports.get_by_id(story_id)
        allowed = _STORY_AUTH if viewer_id else _STORY_ANON
        if story is None or story.visibility not in allowed:
            raise NotFound("no such story")
        return story

    async def _entity_label(self, entity_type: str, entity_id: str, viewer_id: str) -> str:
        if entity_type == "story":
            return (await self._story_visible(entity_id, viewer_id)).title
        label = await self._entities.label(entity_type, entity_id)
        if label is None:
            raise NotFound(f"no such {entity_type}")
        return label

    async def _visible_thread(self, discussion_id: str, viewer_id: str | None,
                              moderator: bool) -> Discussion:
        try:
            uuid.UUID(discussion_id)
        except ValueError as exc:
            raise NotFound(NO_DISCUSSION) from exc
        thread = await self._repo.get(discussion_id, viewer_id)
        if thread is None:
            raise NotFound(NO_DISCUSSION)
        own = viewer_id is not None and thread.author_id == viewer_id
        if not (thread.status == "published" or moderator
                or (own and thread.status != "removed")):
            raise NotFound(NO_DISCUSSION)
        if thread.entity_type == "story":
            await self._story_visible(thread.entity_id, viewer_id)
        return thread

    async def _post(self, post_id: str) -> Post:
        try:
            uuid.UUID(post_id)
        except ValueError as exc:
            raise NotFound(NO_POST) from exc
        post = await self._repo.get_post(post_id)
        if post is None:
            raise NotFound(NO_POST)
        return post

    # ── reading ──────────────────────────────────────────────

    # pylint: disable-next=too-many-arguments
    async def list_for_entity(self, viewer_id: str | None, entity_type: str, entity_id: str,
                              *, sort: str = "voices", limit: int = 20, offset: int = 0) -> dict:
        if entity_type not in ENTITY_TYPES:
            raise InvalidInput(f"unknown entity type {entity_type!r}")
        if sort not in SORTS:
            raise InvalidInput(f"unknown sort {sort!r}")
        if entity_type == "story":
            await self._story_visible(entity_id, viewer_id)
        rows = await self._repo.list_for_entity(entity_type, entity_id, viewer_id=viewer_id,
                                                sort=sort, limit=limit + 1, offset=offset)
        return {"items": [_thread_view(t, viewer_id=viewer_id) for t in rows[:limit]],
                "has_more": len(rows) > limit}

    async def recent(self, *, limit: int = 20, offset: int = 0) -> dict:
        rows = await self._repo.list_recent(limit=limit + 1, offset=offset)
        # A story's discussions show only where the story is openly public.
        shown = []
        for thread in rows[:limit]:
            if thread.entity_type == "story":
                story = await self._reports.get_by_id(thread.entity_id)
                if story is None or story.visibility not in _STORY_ANON:
                    continue
            shown.append(_thread_view(thread, viewer_id=None))
        return {"items": shown, "has_more": len(rows) > limit}

    async def counts(self, entity_type: str, entity_ids: list[str]) -> dict:
        if entity_type not in ENTITY_TYPES or entity_type == "story":
            raise InvalidInput(f"no counts for entity type {entity_type!r}")
        return {"counts": await self._repo.counts(entity_type, entity_ids[:200])}

    async def thread(self, viewer_id: str | None, discussion_id: str) -> dict:
        principal = await self._principal(viewer_id)
        moderator = self._moderator(principal)
        thread = await self._visible_thread(discussion_id, viewer_id, moderator)
        posts = [p for p in await self._repo.posts(thread.id)
                 if p.status == "published" or moderator
                 or (p.author_id == viewer_id and p.status != "removed")]
        following = bool(viewer_id) and await self._repo.is_following(thread.id, viewer_id)
        if following:
            await self._repo.mark_seen(thread.id, viewer_id)
        return {
            **_thread_view(thread, viewer_id=viewer_id),
            "following": following,
            "posts": [_post_view(p, viewer_id=viewer_id, moderator=moderator) for p in posts],
            "can": {
                "post": self._authz.can_do(principal, Action.DISCUSSIONS_POST),
                "voice": (self._authz.can_do(principal, Action.DISCUSSIONS_VOICE)
                          and thread.author_id != viewer_id),
                "report": self._authz.can_do(principal, Action.DISCUSSIONS_REPORT),
                "moderate": moderator,
            },
        }

    # ── writing ──────────────────────────────────────────────

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    async def start(self, user_id: str, entity_type: str, entity_id: str,
                    title: str, body: str) -> dict:
        if entity_type not in ENTITY_TYPES:
            raise InvalidInput(f"unknown entity type {entity_type!r}")
        title = _text(title, low=MIN_TITLE, high=MAX_TITLE, what="title")
        body = _text(body, low=1, high=MAX_BODY, what="text")
        principal = await self._authz.principal(user_id)
        await self._authz.require(principal, Action.DISCUSSIONS_POST)
        await self._require_can_post(user_id)
        label = await self._entity_label(entity_type, entity_id, user_id)
        thread, opening = await self._repo.create(
            Discussion(entity_type=entity_type, entity_id=entity_id, entity_label=label,
                       title=title, author_id=user_id),
            Post(author_id=user_id, body_md=body, status="pending"),
        )
        # Starting a discussion follows it: the author wants to know.
        await self._repo.set_follow(thread.id, user_id, True)
        return {**_thread_view(thread, viewer_id=user_id),
                "posts": [_post_view(opening, viewer_id=user_id, moderator=False)]}

    async def comment(self, user_id: str, discussion_id: str, body: str,
                      reply_to: str | None = None) -> dict:
        body = _text(body, low=1, high=MAX_BODY, what="text")
        principal = await self._authz.principal(user_id)
        await self._authz.require(principal, Action.DISCUSSIONS_POST)
        thread = await self._visible_thread(discussion_id, user_id, moderator=False)
        if thread.status != "published":
            raise InvalidInput("this discussion is not open for comments yet", code="discussion_not_open")
        parent_id = None
        if reply_to:
            parent = await self._post(reply_to)
            if parent.discussion_id != thread.id or parent.status != "published":
                raise NotFound("no such post to reply to")
            # One level of replies: answering a reply joins its parent, and
            # answering the opening post is an ordinary comment.
            if not parent.is_opening:
                parent_id = parent.reply_to or parent.id
        await self._require_can_post(user_id)
        post = await self._repo.add_post(Post(discussion_id=thread.id, author_id=user_id,
                                              body_md=body, reply_to=parent_id, status="pending"))
        await self._repo.set_follow(thread.id, user_id, True)
        return _post_view(post, viewer_id=user_id, moderator=False)

    async def post(self, viewer_id: str, post_id: str) -> dict:
        """One post as its author sees it — what the composer polls while
        the check runs."""
        principal = await self._principal(viewer_id)
        moderator = self._moderator(principal)
        post = await self._post(post_id)
        if post.author_id != viewer_id and not moderator and post.status != "published":
            raise NotFound(NO_POST)
        return _post_view(post, viewer_id=viewer_id, moderator=moderator)

    async def voice(self, user_id: str, discussion_id: str) -> dict:
        principal = await self._authz.principal(user_id)
        await self._authz.require(principal, Action.DISCUSSIONS_VOICE)
        thread = await self._visible_thread(discussion_id, user_id, moderator=False)
        if thread.status != "published":
            raise NotFound(NO_DISCUSSION)
        if thread.author_id == user_id:
            raise InvalidInput("you cannot give your own discussion a voice", code="own_discussion_voice")
        await self._repo.set_voice(thread.id, user_id, not thread.voiced)
        after = await self._repo.get(thread.id, user_id)
        return {"voices": after.voice_count if after else 0,
                "voiced": bool(after and after.voiced)}

    async def follow(self, user_id: str, discussion_id: str) -> dict:
        """Follow a discussion, or stop following it."""
        if await self._authz.principal(user_id) is None:
            raise PermissionDenied("sign in to follow a discussion", code="sign_in_required")
        thread = await self._visible_thread(discussion_id, user_id, moderator=False)
        if thread.status != "published":
            raise NotFound(NO_DISCUSSION)
        on = not await self._repo.is_following(thread.id, user_id)
        await self._repo.set_follow(thread.id, user_id, on)
        return {"following": on}

    async def following(self, user_id: str, *, limit: int = 20, offset: int = 0) -> dict:
        """What the reader follows, with what is new since they last looked."""
        rows = await self._repo.following(user_id, limit=limit + 1, offset=offset)
        items = []
        for thread, new_posts in rows[:limit]:
            if thread.entity_type == "story":
                story = await self._reports.get_by_id(thread.entity_id)
                if story is None or story.visibility not in _STORY_AUTH:
                    continue
            items.append({**_thread_view(thread, viewer_id=user_id), "new_posts": new_posts})
        return {"items": items, "has_more": len(rows) > limit}

    async def remove(self, user_id: str, post_id: str) -> dict:
        principal = await self._authz.principal(user_id)
        moderator = self._moderator(principal)
        post = await self._post(post_id)
        if post.author_id != user_id and not moderator:
            raise PermissionDenied("only the author or a moderator can remove a post", code="author_or_moderator_only")
        if post.status != "removed":
            if post.author_id == user_id:
                post = await self._repo.update_post(post.id, status="removed") or post
            else:
                post = await self._repo.decide(post.id, "removed", user_id,
                                               "removed by a moderator") or post
            await self._went_private(post)
        return _post_view(post, viewer_id=user_id, moderator=moderator)

    async def report(self, user_id: str, post_id: str, reason: str, details: str = "") -> dict:
        principal = await self._authz.principal(user_id)
        await self._authz.require(principal, Action.DISCUSSIONS_REPORT)
        if reason not in REPORT_REASONS:
            raise InvalidInput(f"unknown reason {reason!r}")
        post = await self._post(post_id)
        if post.status != "published":
            raise NotFound(NO_POST)
        if post.author_id == user_id:
            raise InvalidInput("you cannot report your own post", code="own_post_report")
        await self._visible_thread(post.discussion_id, user_id, moderator=False)
        await self._repo.add_report(post.id, user_id, reason, (details or "").strip()[:1000])
        if await self._repo.open_report_count(post.id) >= REPORTS_TO_HOLD:
            await self._went_private(await self._repo.update_post(post.id, status="held"))
        return {"reported": True}

    async def appeal(self, user_id: str, post_id: str, note: str) -> dict:
        principal = await self._authz.principal(user_id)
        await self._authz.require(principal, Action.DISCUSSIONS_APPEAL)
        note = _text(note, low=1, high=MAX_APPEAL, what="appeal")
        post = await self._post(post_id)
        if post.author_id != user_id:
            raise NotFound(NO_POST)
        if post.appeal is not None:
            raise Conflict("this post has already been appealed", code="already_appealed")
        if post.status != "blocked":
            raise InvalidInput("only a blocked post can be appealed", code="appeal_not_blocked")
        post = await self._repo.update_post(post.id, status="held", appeal=note,
                                            appealed_at=self._clock()) or post
        return _post_view(post, viewer_id=user_id, moderator=False)

    # ── moderators ───────────────────────────────────────────

    async def queue(self, user_id: str, limit: int = 50) -> dict:
        principal = await self._authz.principal(user_id)
        await self._authz.require(principal, Action.DISCUSSIONS_MODERATE)
        rows = await self._repo.queue(limit)
        repeat = await self._repo.repeat_blockers(self._clock() - STRIKE_WINDOW, REPEAT_BLOCKS)
        return {
            "items": [{"post": _post_view(p, viewer_id=user_id, moderator=True),
                       "discussion": _thread_view(t, viewer_id=user_id)} for p, t in rows],
            "repeat_blockers": repeat,
        }

    async def decide(self, user_id: str, post_id: str, decision: str, reason: str = "") -> dict:
        principal = await self._authz.principal(user_id)
        await self._authz.require(principal, Action.DISCUSSIONS_MODERATE)
        if decision not in DECISIONS:
            raise InvalidInput(f"unknown decision {decision!r}")
        post = await self._post(post_id)
        decided = await self._repo.decide(post.id, DECISIONS[decision], user_id,
                                          (reason or "").strip()[:500])
        if decided is None:
            raise NotFound(NO_POST)
        if decided.status == "published":
            await self._went_public(decided)
        else:
            await self._went_private(decided)
        return _post_view(decided, viewer_id=user_id, moderator=True)

    # ── the moderation worker ────────────────────────────────

    async def apply_verdict(self, post: Post, verdict: ModerationResult) -> Post | None:
        """Record the model's answer. A post that stopped being pending while
        it was checked (its author removed it) is left as it is."""
        current = await self._repo.get_post(post.id)
        if current is None or current.status != "pending":
            return current
        status = _VERDICT_STATUS[verdict.verdict]
        fields: dict = {"status": status,
                        "moderation": {**verdict.as_dict(), "attempts": current.attempts}}
        if status == "blocked":
            fields["blocked_at"] = self._clock()
        updated = await self._repo.update_post(post.id, **fields)
        await self._went_public(updated)
        return updated

    async def record_failure(self, post: Post, error: str) -> Post | None:
        """The check failed. Try again later — or, after the last attempt,
        hand the post to a person. Never publish it unread."""
        current = await self._repo.get_post(post.id)
        if current is None or current.status != "pending":
            return current
        moderation = {**current.moderation, "error": error[:300], "attempts": current.attempts}
        if current.attempts >= MAX_ATTEMPTS:
            return await self._repo.update_post(post.id, status="held", moderation=moderation)
        retry = self._clock() + timedelta(seconds=30 * current.attempts)
        return await self._repo.update_post(post.id, moderation=moderation, next_attempt_at=retry)
