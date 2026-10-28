from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.achievement import Achievement
from src.infra.postgres.models import UserAchievementModel, UserTourModel
from src.repositories.achievement_repository import AchievementRepository


class PgAchievementRepository(AchievementRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def award(self, user_id: str, code: str, ref: str | None = None) -> Achievement | None:
        # In a savepoint, like the live log: an award rides along with the
        # write that earned it, and a failure here must not take that write
        # down with it. ON CONFLICT DO NOTHING makes a second award a no-op.
        async with self._session.begin_nested():
            row = (await self._session.execute(
                pg_insert(UserAchievementModel)
                .values(user_id=user_id, code=code, ref=ref)
                .on_conflict_do_nothing(index_elements=["user_id", "code"])
                .returning(UserAchievementModel.awarded_at)
            )).first()
        await self._session.commit()
        if row is None:
            return None
        return Achievement(user_id=user_id, code=code, ref=ref, awarded_at=row.awarded_at)

    async def list(self, user_id: str) -> list[Achievement]:
        rows = (await self._session.scalars(
            select(UserAchievementModel)
            .where(UserAchievementModel.user_id == user_id)
            .order_by(UserAchievementModel.awarded_at, UserAchievementModel.code)
        )).all()
        return [Achievement(user_id=r.user_id, code=r.code, ref=r.ref,
                            awarded_at=r.awarded_at) for r in rows]

    async def tours(self, user_id: str) -> dict[str, str]:
        rows = (await self._session.execute(
            select(UserTourModel.tour, UserTourModel.status)
            .where(UserTourModel.user_id == user_id)
        )).all()
        return {r.tour: r.status for r in rows}

    async def set_tour(self, user_id: str, tour: str, status: str) -> None:
        await self._session.execute(
            pg_insert(UserTourModel)
            .values(user_id=user_id, tour=tour, status=status)
            .on_conflict_do_update(
                index_elements=["user_id", "tour"],
                set_={"status": status, "updated_at": datetime.now(timezone.utc)},
            )
        )
        await self._session.commit()

    async def forget_tours(self, user_id: str) -> None:
        await self._session.execute(
            delete(UserTourModel).where(UserTourModel.user_id == user_id))
        await self._session.commit()
