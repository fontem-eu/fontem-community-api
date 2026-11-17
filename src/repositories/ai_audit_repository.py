"""Repository ABC for reading the AI audit record (admin only, read-only)."""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

from src.domain.ai_audit import AiAuditCursor, AiAuditFilter, AiInteraction


class AiAuditRepository(ABC):
    @abstractmethod
    async def page(self, flt: AiAuditFilter, *, before: AiAuditCursor | None,
                   limit: int) -> list[AiInteraction]:
        """Up to `limit` interactions matching `flt`, newest first (ties by id,
        descending), strictly after `before` when it is given."""

    @abstractmethod
    async def get(self, interaction_id: str) -> AiInteraction | None:
        """One interaction, or None."""

    @abstractmethod
    async def summary(self, *, since: datetime) -> dict:
        """Counts, costs and timings of the interactions since `since`.

        ``{"totals": {...}, "by_day": [...], "by_model": [...]}``; see
        PgAiAuditRepository.summary for every field.
        """
