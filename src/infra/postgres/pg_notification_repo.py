from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import delete, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.notification import Notification
from src.infra.postgres.models import NotificationModel
from src.repositories.notification_repository import NotificationRepository


def _domain(row: NotificationModel) -> Notification:
    return Notification(
        id=row.id, user_id=row.user_id, kind=row.kind, reason=row.reason,
        subject_type=row.subject_type, subject_id=row.subject_id,
        object_id=row.object_id, actor_id=row.actor_id, data=dict(row.data or {}),
        created_at=row.created_at, read_at=row.read_at,
    )


class PgNotificationRepository(NotificationRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add_many(self, notifications: list[Notification]) -> list[Notification]:
        if not notifications:
            return []
        stmt = (
            pg_insert(NotificationModel)
            .values([{
                "user_id": n.user_id, "kind": n.kind, "reason": n.reason,
                "subject_type": n.subject_type, "subject_id": n.subject_id,
                "object_id": n.object_id, "actor_id": n.actor_id, "data": n.data,
            } for n in notifications])
            # A post published, held and published again is still one post.
            .on_conflict_do_nothing(constraint="uq_notifications_user_object")
            .returning(NotificationModel)
        )
        rows = (await self._session.scalars(stmt)).all()
        await self._session.commit()
        return [_domain(r) for r in rows]

    async def list_for_user(self, user_id: str, *, limit: int,
                            before: tuple[datetime, str] | None = None) -> list[Notification]:
        stmt = select(NotificationModel).where(NotificationModel.user_id == user_id)
        if before is not None:
            stmt = stmt.where(tuple_(NotificationModel.created_at, NotificationModel.id) < before)
        stmt = stmt.order_by(NotificationModel.created_at.desc(),
                             NotificationModel.id.desc()).limit(limit)
        return [_domain(r) for r in (await self._session.scalars(stmt)).all()]

    async def unread_count(self, user_id: str) -> int:
        return (await self._session.execute(
            text("SELECT count(*) FROM notifications "
                 "WHERE user_id = CAST(:u AS uuid) AND read_at IS NULL"),
            {"u": user_id},
        )).scalar_one()

    async def mark_read(self, user_id: str, *, ids: list[str] | None = None,
                        subject_id: str | None = None, everything: bool = False) -> int:
        stmt = update(NotificationModel).where(
            NotificationModel.user_id == user_id, NotificationModel.read_at.is_(None))
        if everything:
            pass
        elif ids:
            stmt = stmt.where(NotificationModel.id.in_(ids))
        elif subject_id:
            stmt = stmt.where(NotificationModel.subject_id == subject_id)
        else:
            return 0
        result = await self._session.execute(stmt.values(read_at=datetime.now(timezone.utc)))
        await self._session.commit()
        return result.rowcount or 0

    async def withdraw(self, object_id: str) -> list[str]:
        result = await self._session.execute(
            delete(NotificationModel).where(NotificationModel.object_id == object_id)
            .returning(NotificationModel.user_id))
        users = [r[0] for r in result]
        await self._session.commit()
        return users
