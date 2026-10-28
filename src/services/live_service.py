"""Telling browsers that something they can see has changed.

Services that change something people look at call :meth:`LiveService.publish`
after the change is stored, with the users who may see it. The event lands
in the change log and wakes every API process listening (see
src/services/live_hub.py), which forwards it to the open streams of the
users in its audience.

Best-effort, like the activity log: the change has already been made, and a
browser that misses its event sees the new state at its next load. A
failure here is logged and swallowed, never turned into a failed request.
"""
from __future__ import annotations

import logging

from src.domain.live import EntityChange, LiveEvent
from src.repositories.live_repository import LiveRepository
from src.services import audit_context

logger = logging.getLogger(__name__)

#: How many unseen entities one call returns. A person away for a month
#: while the assistant worked comes back to a few dozen marks, not this.
MAX_UNSEEN = 500


class LiveService:
    def __init__(self, repo: LiveRepository) -> None:
        self._repo = repo

    # One argument per field an event carries; grouping them would only hide that.
    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    async def publish(
        self, topic_type: str, topic_id: str, entity_type: str, entity_id: str,
        action: str, *, audience, part: str | None = None,
        actor_id: str | None = None, echo_to_origin: bool = False,
    ) -> LiveEvent | None:
        """Record a change and wake the streams of ``audience``.

        Who did it and from which tab come from the audit context the request
        (or the assistant's turn) installed; ``actor_id`` overrides the actor
        for work done outside a request, such as the moderation worker.

        The tab that made a change ignores its echo, having applied it already.
        ``echo_to_origin`` leaves the tab out of the event for news that tab
        cannot know yet — a badge its request happened to earn.
        """
        people = sorted({a for a in audience if a})
        if not people:
            return None
        ctx = audit_context.current()
        event = LiveEvent(
            topic_type=topic_type, topic_id=topic_id, entity_type=entity_type,
            entity_id=entity_id, action=action, part=part,
            actor_id=actor_id or ctx.actor_id or None, actor_kind=ctx.actor_kind,
            client_id=None if echo_to_origin else ctx.client_id, audience=people,
        )
        try:
            return await self._repo.append(event)
        except Exception:  # pylint: disable=broad-except
            logger.warning("live: could not publish %s %s %s", entity_type, entity_id, action,
                           exc_info=True)
            return None

    async def unseen(self, user_id: str, topic_types: list[str]) -> list[EntityChange]:
        """What changed since ``user_id`` last opened it, newest first."""
        changes = await self._repo.changes_for(user_id, topic_types, limit=MAX_UNSEEN * 2)
        seen = await self._repo.seen(user_id, [(c.entity_type, c.entity_id) for c in changes])
        return [c for c in changes
                if c.unseen_by(user_id, seen.get((c.entity_type, c.entity_id), 0))][:MAX_UNSEEN]

    async def mark_seen(self, user_id: str, keys: list[tuple[str, str]]) -> None:
        await self._repo.mark_seen(user_id, keys)

    async def forget_user(self, user_id: str) -> None:
        await self._repo.forget_user(user_id)
