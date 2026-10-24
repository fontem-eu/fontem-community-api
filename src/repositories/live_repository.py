from __future__ import annotations

from abc import ABC, abstractmethod

from src.domain.live import EntityChange, LiveEvent


class LiveRepository(ABC):
    """The change log, the latest change per entity, and seen marks."""

    @abstractmethod
    async def append(self, event: LiveEvent) -> LiveEvent:
        """Log ``event``, record it as its entity's latest change (or forget the
        entity, for a delete), and wake every listening stream. Returns the
        event with its ``seq``."""

    @abstractmethod
    async def since(self, seq: int, limit: int) -> list[LiveEvent]:
        """Events after ``seq``, oldest first."""

    @abstractmethod
    async def bounds(self) -> tuple[int, int]:
        """(oldest seq still kept - 1, newest seq), (0, 0) when empty. A replay
        from below the first is incomplete."""

    @abstractmethod
    async def changes_for(self, user_id: str, topic_types: list[str],
                          limit: int) -> list[EntityChange]:
        """Latest changes, newest first, to entities of those topic types whose
        audience includes ``user_id``."""

    @abstractmethod
    async def seen(self, user_id: str, keys: list[tuple[str, str]]) -> dict[tuple[str, str], int]:
        """The seen seq per (entity_type, entity_id); absent means never."""

    @abstractmethod
    async def mark_seen(self, user_id: str, keys: list[tuple[str, str]]) -> None:
        """Record that ``user_id`` has seen each entity as it is now: up to its
        latest change. An entity with no recorded change has nothing to see."""

    @abstractmethod
    async def forget_user(self, user_id: str) -> None:
        """Erase a user from the log: their events, their place in audiences,
        their seen marks."""
