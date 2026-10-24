from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from typing import Callable

from src.domain.live import TRACKED_TYPES, EntityChange, LiveEvent
from src.repositories.live_repository import LiveRepository


class InMemoryLiveRepository(LiveRepository):
    def __init__(self) -> None:
        self._events: list[LiveEvent] = []
        self._changes: dict[tuple[str, str], EntityChange] = {}
        self._seen: dict[tuple[str, str, str], int] = {}
        self._next = 1
        #: Called after each append — the in-memory stand-in for pg_notify.
        self.on_append: list[Callable[[], None]] = []

    async def append(self, event: LiveEvent) -> LiveEvent:
        event.seq = self._next
        self._next += 1
        event.created_at = event.created_at or datetime.now(timezone.utc)
        self._events.append(deepcopy(event))
        if event.entity_type in TRACKED_TYPES:
            self._track(event)
        for wake in list(self.on_append):
            wake()
        return deepcopy(event)

    def _track(self, event: LiveEvent) -> None:
        key = (event.entity_type, event.entity_id)
        if event.action == "deleted":
            if event.entity_type == event.topic_type:
                for k, c in list(self._changes.items()):
                    if (c.topic_type, c.topic_id) == (event.topic_type, event.topic_id):
                        del self._changes[k]
            self._changes.pop(key, None)
            return
        self._changes[key] = EntityChange(
            entity_type=event.entity_type, entity_id=event.entity_id,
            topic_type=event.topic_type, topic_id=event.topic_id, seq=event.seq or 0,
            actor_id=event.actor_id, actor_kind=event.actor_kind,
            audience=list(event.audience), changed_at=event.created_at,
        )

    def all_events(self) -> list[LiveEvent]:
        """Every logged event, copied. In-memory only, for tests."""
        return deepcopy(self._events)

    async def since(self, seq: int, limit: int) -> list[LiveEvent]:
        return deepcopy([e for e in self._events if (e.seq or 0) > seq][:limit])

    async def bounds(self) -> tuple[int, int]:
        if not self._events:
            return (0, 0)
        return (self._events[0].seq - 1, self._events[-1].seq)

    async def changes_for(self, user_id: str, topic_types: list[str],
                          limit: int) -> list[EntityChange]:
        rows = [c for c in self._changes.values()
                if c.topic_type in topic_types and user_id in c.audience]
        rows.sort(key=lambda c: c.seq, reverse=True)
        return deepcopy(rows[:limit])

    async def seen(self, user_id: str, keys: list[tuple[str, str]]) -> dict[tuple[str, str], int]:
        out = {}
        for t, i in keys:
            if (user_id, t, i) in self._seen:
                out[(t, i)] = self._seen[(user_id, t, i)]
        return out

    async def mark_seen(self, user_id: str, keys: list[tuple[str, str]]) -> None:
        for key in keys:
            change = self._changes.get(key)
            if change is not None:
                mark = (user_id, *key)
                self._seen[mark] = max(self._seen.get(mark, 0), change.seq)

    async def forget_user(self, user_id: str) -> None:
        self._events = [e for e in self._events if e.actor_id != user_id]
        for e in self._events:
            e.audience = [a for a in e.audience if a != user_id]
        for c in self._changes.values():
            if c.actor_id == user_id:
                c.actor_id = None
            c.audience = [a for a in c.audience if a != user_id]
        self._seen = {k: v for k, v in self._seen.items() if k[0] != user_id}
