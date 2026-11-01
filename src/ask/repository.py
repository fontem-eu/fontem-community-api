"""Where answered queries are kept. See AskQueryModel."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.infra.postgres.models import AskQueryModel


class AskRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, **fields) -> AskQueryModel:
        row = AskQueryModel(**fields)
        self._session.add(row)
        await self._session.flush()
        return row

    async def get(self, ask_id: str) -> AskQueryModel | None:
        return await self._session.get(AskQueryModel, ask_id)

    async def finish(self, ask_id: str, **fields) -> None:
        row = await self._session.get(AskQueryModel, ask_id)
        if row is None:
            return
        for key, value in fields.items():
            setattr(row, key, value)
        row.finished_at = datetime.now(timezone.utc)
        await self._session.flush()

    async def recent_for_user(self, user_id: str, limit: int = 20) -> list[AskQueryModel]:
        result = await self._session.execute(
            select(AskQueryModel).where(AskQueryModel.user_id == user_id)
            .order_by(AskQueryModel.created_at.desc()).limit(limit))
        return list(result.scalars())

    async def commit(self) -> None:
        await self._session.commit()
