from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

from src.domain.notification import Notification
from src.repositories.notification_repository import NotificationRepository


class InMemoryNotificationRepository(NotificationRepository):
    def __init__(self) -> None:
        self._rows: list[Notification] = []

    async def add_many(self, notifications: list[Notification]) -> list[Notification]:
        added = []
        for n in notifications:
            if any((r.user_id, r.kind, r.object_id) == (n.user_id, n.kind, n.object_id)
                   for r in self._rows):
                continue
            row = deepcopy(n)
            row.id = row.id or str(uuid4())
            row.created_at = row.created_at or datetime.now(timezone.utc)
            self._rows.append(row)
            added.append(deepcopy(row))
        return added

    def all_rows(self) -> list[Notification]:
        """Every notification, copied. In-memory only, for tests."""
        return deepcopy(self._rows)

    async def list_for_user(self, user_id: str, *, limit: int,
                            before: tuple[datetime, str] | None = None) -> list[Notification]:
        rows = sorted((r for r in self._rows if r.user_id == user_id),
                      key=lambda r: (r.created_at, r.id), reverse=True)
        if before is not None:
            rows = [r for r in rows if (r.created_at, r.id) < before]
        return deepcopy(rows[:limit])

    async def unread_count(self, user_id: str) -> int:
        return sum(1 for r in self._rows if r.user_id == user_id and r.read_at is None)

    async def mark_read(self, user_id: str, *, ids: list[str] | None = None,
                        subject_id: str | None = None, everything: bool = False) -> int:
        if not (everything or ids or subject_id):
            return 0
        now, count = datetime.now(timezone.utc), 0
        for r in self._rows:
            if r.user_id != user_id or r.read_at is not None:
                continue
            if everything or (ids and r.id in ids) or (not ids and r.subject_id == subject_id):
                r.read_at, count = now, count + 1
        return count

    async def withdraw(self, object_id: str) -> list[str]:
        users = [r.user_id for r in self._rows if r.object_id == object_id]
        self._rows = [r for r in self._rows if r.object_id != object_id]
        return users
