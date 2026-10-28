from __future__ import annotations

from datetime import datetime, timezone

from src.domain.achievement import Achievement
from src.repositories.achievement_repository import AchievementRepository


class InMemoryAchievementRepository(AchievementRepository):
    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], Achievement] = {}
        self._tours: dict[str, dict[str, str]] = {}

    async def award(self, user_id: str, code: str, ref: str | None = None) -> Achievement | None:
        if (user_id, code) in self._rows:
            return None
        row = Achievement(user_id=user_id, code=code, ref=ref,
                          awarded_at=datetime.now(timezone.utc))
        self._rows[(user_id, code)] = row
        return row

    async def list(self, user_id: str) -> list[Achievement]:
        return sorted((r for (uid, _), r in self._rows.items() if uid == user_id),
                      key=lambda r: r.awarded_at)

    async def tours(self, user_id: str) -> dict[str, str]:
        return dict(self._tours.get(user_id, {}))

    async def set_tour(self, user_id: str, tour: str, status: str) -> None:
        self._tours.setdefault(user_id, {})[tour] = status

    async def forget_tours(self, user_id: str) -> None:
        self._tours.pop(user_id, None)
