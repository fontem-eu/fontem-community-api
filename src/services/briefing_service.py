"""Briefings: the public catalogue, and watching one.

A BRIEFING is the public name for a query group. Watching one is
``(briefing, my regions, how much I want)`` — a volume, never a threshold,
because the same threshold cannot serve a NUTS-3 region and the whole EU. The
ranking that turns a volume into items lives in the repository, against the
materialised table, so it can be recomputed for whatever regions the watcher
picked without re-running anything upstream.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timezone

from loguru import logger

from src.domain.feed import (
    DEFAULT_VOLUME,
    EVERYWHERE,
    MAX_VOLUME,
    MIN_VOLUME,
    WATCH_BY_DEFAULT,
    WATCH_BY_READER,
    Watch,
)
from src.domain.named_query import QueryGroup
from src.repositories.feed_repository import FeedRepository
from src.repositories.named_query_repository import NamedQueryRepository
from src.services.exceptions import InvalidInput, NotFound, PermissionDenied
from src.services.title_translations import TitleTranslator, clean_lang, localise

# How much history a feed shows. Four weeks so a reader that has been away for
# a fortnight still sees what it missed, without the feed becoming an archive.
FEED_WEEKS = 4



def feed_weeks(group: QueryGroup) -> int:
    """How many weeks of a briefing a reader is shown: four, counted from
    when an item can first be found. A source that publishes weeks after the
    event would otherwise have most of its four weeks gone on arrival."""
    late_by = max((query.lag_days or 0 for query in group.queries), default=0)
    return FEED_WEEKS + late_by // 7


# NUTS codes are 2-5 characters: a country, then up to three levels. 'EU' is
# the one non-NUTS value, meaning everywhere.
_MAX_REGION_LEN = 5
_MAX_REGIONS = 40
#: CPV divisions asked for at once (a theme is one; the cap bounds the SQL).
_MAX_DIVISIONS = 10

# Watches are cheap but not free: each one is a query against the items table
# every time the reading page loads. A ceiling stops a script turning one
# account into a load generator, and nobody legitimately follows 60 things.
MAX_WATCHES = 60


class BriefingService:
    def __init__(self, catalogue: NamedQueryRepository, feed: FeedRepository,
                 translator: TitleTranslator | None = None, achievements=None) -> None:
        self._catalogue = catalogue
        self._feed = feed
        # AchievementService, optional: a first watch is a badge.
        self._achievements = achievements
        # None: items are shown as stored (tests, and anything that does
        # not render for a reader, like the Atom feed).
        self._translator = translator

    # ── public catalogue ─────────────────────────────────────
    async def list_briefings(self) -> list[QueryGroup]:
        """Public briefings that actually have something published in them.

        A briefing with nothing published is omitted rather than shown empty:
        an empty shelf reads as a broken product, and there is nothing a
        visitor could do about it.
        """
        groups = await self._catalogue.list_groups(visibility="public")
        out = []
        for group in groups:
            group.queries = [q for q in group.queries if q.status == "published"]
            if group.queries:
                out.append(group)
        return out

    async def get_briefing(self, slug: str) -> QueryGroup:
        group = await self._catalogue.get_group_by_slug(slug)
        if group is None or group.visibility != "public":
            raise NotFound(f"Briefing '{slug}' not found")
        group.queries = [q for q in group.queries if q.status == "published"]
        return group

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    async def preview(self, slug: str, nuts: list[str] | None = None,
                      volume: int = DEFAULT_VOLUME, lang: str | None = None,
                      cpv: list[str] | None = None) -> list:
        """What this briefing looks like for these regions, without watching it.

        Reads the materialised table, so it costs a query against our own
        Postgres rather than an execution against the graph. With ``lang``,
        contract and grant headlines are shown in that language where a
        translation exists (see title_translations), the original kept.
        With ``cpv`` (two-digit CPV divisions), only contracts buying in
        them: the theme chips over the feed.
        """
        group = await self.get_briefing(slug)
        items = await self._feed.rank_items(
            group.id, self._clean_regions(nuts), self._clean_volume(volume), feed_weeks(group),
            divisions=self._clean_divisions(cpv),
        )
        return await localise(items, clean_lang(lang), self._translator)

    # ── watching ─────────────────────────────────────────────
    @staticmethod
    def _clean_regions(nuts: list[str] | None) -> list[str]:
        regions = [str(r).strip().upper() for r in (nuts or []) if str(r).strip()]
        if not regions or EVERYWHERE in regions:
            # Everywhere subsumes any other selection; keeping both would
            # imply a narrowing that does not happen.
            return [EVERYWHERE]
        if len(regions) > _MAX_REGIONS:
            raise InvalidInput(f"At most {_MAX_REGIONS} regions can be watched at once",
                               code="too_many_regions", params={"max": _MAX_REGIONS})
        for region in regions:
            if len(region) > _MAX_REGION_LEN or not region.isalnum():
                raise InvalidInput(f"'{region}' is not a NUTS region code")
        return sorted(set(regions))

    @staticmethod
    def _clean_divisions(cpv: list[str] | None) -> list[str]:
        """Two-digit CPV divisions ("45"), sorted, each once. None or empty
        asks for no filter."""
        divisions = sorted({str(d).strip() for d in (cpv or []) if str(d).strip()})
        if len(divisions) > _MAX_DIVISIONS:
            raise InvalidInput(f"At most {_MAX_DIVISIONS} CPV divisions at once")
        for division in divisions:
            if len(division) != 2 or not division.isdigit():
                raise InvalidInput(f"'{division}' is not a CPV division (two digits, e.g. 45)")
        return divisions

    @staticmethod
    def _clean_volume(volume: int | None) -> int:
        value = int(volume if volume is not None else DEFAULT_VOLUME)
        if not MIN_VOLUME <= value <= MAX_VOLUME:
            raise InvalidInput(
                f"Choose between {MIN_VOLUME} and {MAX_VOLUME} items a week")
        return value

    async def watch(self, user_id: str, slug: str, nuts: list[str] | None = None,
                    volume: int | None = None) -> Watch:
        """Add a watch on a briefing.

        NOT idempotent by briefing, deliberately. A reader wanting fifty
        items a week from Coimbra, ten from Portugal and ten from the whole
        EU is asking for three watches on one briefing, and an earlier version
        of this collapsed them into one — silently overwriting the previous
        answer each time. Each watch is now an independent subscription with
        its own feed URL.

        The guard against genuine accidents is narrower: an exact duplicate —
        same briefing, same regions, same volume — returns the existing watch
        instead of minting a second identical feed, because that is a
        double-click, not an intention.
        """
        group = await self.get_briefing(slug)
        regions = self._clean_regions(nuts)
        per_week = self._clean_volume(volume)

        held = await self._feed.list_watches(user_id)
        for existing in held:
            if (existing.group_id == group.id
                    and existing.nuts == regions
                    and existing.volume_per_week == per_week):
                if existing.origin == WATCH_BY_READER:
                    return existing
                # Asking for what one was given is choosing it.
                existing.origin = WATCH_BY_READER
                return await self._feed.update_watch(existing)

        if len(held) >= MAX_WATCHES:
            raise InvalidInput(
                f"You can hold {MAX_WATCHES} watches at once. Remove one first.",
                code="too_many_watches", params={"max": MAX_WATCHES})

        watch = await self._new_watch(user_id, group.id, regions, per_week, WATCH_BY_READER)
        if self._achievements is not None:
            await self._achievements.award(user_id, "briefing_watch", slug)
        return watch

    # One argument per thing a watch is made of.
    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    async def _new_watch(self, user_id: str, group_id: str, regions: list[str],
                         per_week: int, origin: str) -> Watch:
        return await self._feed.create_watch(Watch(
            user_id=user_id, group_id=group_id, nuts=regions,
            volume_per_week=per_week, origin=origin,
            # 32 bytes of urlsafe randomness. It is a bearer secret in a URL
            # that will end up in reader logs, so it names the watch and
            # nothing else — no user id, no briefing slug.
            token=secrets.token_urlsafe(32),
        ))

    async def give_defaults(self, user_id: str) -> None:
        """A new account's first watches: every briefing with a default
        volume, EU-wide. Ordinary watches, to change or remove like any
        other; no badge, since the reader did nothing yet.

        For the sign-up, which must not fail over it: an account without its
        default watches is a small loss, an account refused is not.
        """
        try:
            for group in await self.list_briefings():
                if group.default_volume:
                    await self._new_watch(user_id, group.id, [EVERYWHERE],
                                          group.default_volume, WATCH_BY_DEFAULT)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            # The type alone: a database error's text holds the row, and with
            # it the feed's secret token.
            logger.error("default watches not given to {}: {}", user_id, type(exc).__name__)

    async def adjust_watch(self, user_id: str, watch_id: str,
                           nuts: list[str] | None = None,
                           volume: int | None = None) -> Watch:
        """Change one watch's regions or volume, by id.

        By id rather than by briefing, because "the watch on Public
        investment" is no longer a thing that identifies anything.
        """
        watch = await self._feed.get_watch(watch_id)
        if watch is None:
            raise NotFound(f"Watch {watch_id} not found")
        if watch.user_id != user_id:
            raise PermissionDenied("That watch belongs to someone else", code="not_allowed")
        if nuts is not None:
            watch.nuts = self._clean_regions(nuts)
        if volume is not None:
            watch.volume_per_week = self._clean_volume(volume)
        watch.origin = WATCH_BY_READER
        # The token is deliberately untouched: someone's reader is already
        # polling that URL, and changing the scope of a feed is not a reason
        # to break it.
        return await self._feed.update_watch(watch)

    async def list_watches(self, user_id: str) -> list[Watch]:
        return await self._feed.list_watches(user_id)

    async def unwatch(self, user_id: str, watch_id: str) -> None:
        watch = await self._feed.get_watch(watch_id)
        if watch is None:
            raise NotFound(f"Watch {watch_id} not found")
        if watch.user_id != user_id:
            raise PermissionDenied("That watch belongs to someone else", code="not_allowed")
        await self._feed.delete_watch(watch_id)

    # ── the feed itself ──────────────────────────────────────
    async def feed_for_token(self, token: str):
        """Resolve a feed URL to its briefing and items.

        The token is the only credential an Atom reader can carry. It grants
        exactly one thing — this watch's items — and the items are public
        records either way, so a leaked URL exposes a reading list, not data.
        """
        watch = await self._feed.get_watch_by_token(token)
        if watch is None:
            raise NotFound("Feed not found")
        group = await self._catalogue.get_group(watch.group_id)
        if group is None:
            raise NotFound("Feed not found")
        items = await self._feed.rank_items(
            watch.group_id, watch.nuts, watch.volume_per_week, feed_weeks(group),
        )
        await self._feed.mark_polled(watch.id, datetime.now(timezone.utc))
        return watch, group, items
