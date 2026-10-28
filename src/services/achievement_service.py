"""Achievements and guided tours — see src/domain/achievement.py.

``award`` is called by the service that did the thing, after the thing is
stored. It is best-effort in the way the bell and the live stream are: the
story is saved whether or not its badge could be, so a failure here is
logged and swallowed.

A new badge rings the bell and is pushed down the user's live stream, so
an open tab can say so at once — including the tab whose request earned
it, which is why the event is published without that tab's id: the tab
did not know it earned anything.
"""
from __future__ import annotations

import logging

from src.domain.achievement import (
    CLIENT_REPORTED,
    CODES,
    PUBLIC,
    TOUR_STATUSES,
    TOURS,
    Achievement,
)
from src.domain.notification import Notification
from src.repositories.achievement_repository import AchievementRepository
from src.repositories.notification_repository import NotificationRepository
from src.services.exceptions import InvalidInput
from src.services.live_service import LiveService

logger = logging.getLogger(__name__)


def _view(a: Achievement) -> dict:
    return {"code": a.code, "awarded_at": a.awarded_at.isoformat() if a.awarded_at else None}


class AchievementService:
    def __init__(
        self,
        repo: AchievementRepository,
        notifications: NotificationRepository | None = None,
        live: LiveService | None = None,
    ) -> None:
        self._repo = repo
        self._notifications = notifications
        self._live = live

    async def award(self, user_id: str | None, code: str, ref: str | None = None, *,
                    announce: bool = True) -> bool:
        """Give ``user_id`` the badge unless they have it. True if it is new."""
        if not user_id or code not in CODES:
            return False
        try:
            new = await self._repo.award(user_id, code, ref)
            if new is not None and announce:
                await self._announce(new)
            return new is not None
        except Exception:  # pylint: disable=broad-except
            logger.warning("achievements: could not award %s to %s", code, user_id,
                           exc_info=True)
            return False

    async def _announce(self, a: Achievement) -> None:
        if self._notifications is not None:
            await self._notifications.add_many([Notification(
                user_id=a.user_id, kind="achievement", reason="achievement",
                subject_type="user", subject_id=a.user_id, object_id=a.code,
                data={"code": a.code},
            )])
        if self._live is not None:
            await self._live.publish("user", a.user_id, "achievement", a.code, "created",
                                     audience=[a.user_id], echo_to_origin=True)

    async def report(self, user_id: str, code: str) -> dict:
        """A badge the client saw earned (a search, the Atlas). No bell: the
        tab that reports it already knows."""
        if code not in CLIENT_REPORTED:
            raise InvalidInput(f"{code} is not something the client reports")
        return {"new": await self.award(user_id, code, announce=False)}

    async def onboarding(self, user_id: str) -> dict:
        """Everything the client needs to guide one person: their badges and
        which tours they have been through."""
        return {
            "achievements": [_view(a) for a in await self._repo.list(user_id)],
            "tours": await self._repo.tours(user_id),
        }

    async def for_profile(self, user_id: str, *, viewer_id: str | None) -> list[dict]:
        """A profile's badges: all of them to their owner, the public ones to
        everybody else."""
        rows = await self._repo.list(user_id)
        if viewer_id != user_id:
            rows = [a for a in rows if a.code in PUBLIC]
        return [_view(a) for a in rows]

    async def set_tour(self, user_id: str, tour: str, status: str) -> None:
        if tour not in TOURS:
            raise InvalidInput(f"unknown tour {tour}")
        if status not in TOUR_STATUSES:
            raise InvalidInput(f"a tour ends {' or '.join(TOUR_STATUSES)}")
        await self._repo.set_tour(user_id, tour, status)

    async def forget_tours(self, user_id: str) -> None:
        await self._repo.forget_tours(user_id)
