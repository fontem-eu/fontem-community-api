from __future__ import annotations

from abc import ABC, abstractmethod

from src.domain.achievement import Achievement


class AchievementRepository(ABC):
    """A user's achievements and the guided tours they have been through."""

    @abstractmethod
    async def award(self, user_id: str, code: str, ref: str | None = None) -> Achievement | None:
        """Store it unless the user already has it. Returns the new row, or
        None when there was nothing to add."""

    @abstractmethod
    async def list(self, user_id: str) -> list[Achievement]:
        """Oldest first."""

    @abstractmethod
    async def tours(self, user_id: str) -> dict[str, str]:
        """Tour → how it ended ("done" | "skipped")."""

    @abstractmethod
    async def set_tour(self, user_id: str, tour: str, status: str) -> None: ...

    @abstractmethod
    async def forget_tours(self, user_id: str) -> None:
        """Every tour becomes new again ("Replay tours")."""
