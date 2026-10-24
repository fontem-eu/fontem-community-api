from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

from src.domain.notification import Notification


class NotificationRepository(ABC):

    @abstractmethod
    async def add_many(self, notifications: list[Notification]) -> list[Notification]:
        """Store them, skipping any a recipient already has for the same
        object. Returns the ones that were new."""

    @abstractmethod
    async def list_for_user(self, user_id: str, *, limit: int,
                            before: tuple[datetime, str] | None = None) -> list[Notification]:
        """Newest first; ``before`` is an exclusive (created_at, id) cursor."""

    @abstractmethod
    async def unread_count(self, user_id: str) -> int: ...

    @abstractmethod
    async def mark_read(self, user_id: str, *, ids: list[str] | None = None,
                        subject_id: str | None = None, everything: bool = False) -> int:
        """Mark some read: by id, by subject (a discussion), or all."""

    @abstractmethod
    async def withdraw(self, object_id: str) -> list[str]:
        """Delete every notification about ``object_id`` (a post that stopped
        being public). Returns the users who had one."""
