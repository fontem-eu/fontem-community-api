from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import delete, func, select, text, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.live import TRACKED_TYPES, EntityChange, LiveEvent
from src.infra.postgres.models import LiveEntityChangeModel, LiveEventModel, LiveSeenMarkModel
from src.repositories.live_repository import LiveRepository

#: The channel every API process LISTENs on (src/infra/postgres/pg_live_source.py).
#: The payload is only a doorbell: a listener reads the log from its own cursor,
#: so a coalesced or missed notification costs nothing but latency.
CHANNEL = "fontem_live"


def to_event(row) -> LiveEvent:
    return LiveEvent(
        seq=row.seq, topic_type=row.topic_type, topic_id=row.topic_id,
        entity_type=row.entity_type, entity_id=row.entity_id, action=row.action,
        part=row.part, actor_id=row.actor_id, actor_kind=row.actor_kind,
        client_id=row.client_id, audience=list(row.audience or []),
        created_at=row.created_at,
    )


def _change(row: LiveEntityChangeModel) -> EntityChange:
    return EntityChange(
        entity_type=row.entity_type, entity_id=row.entity_id,
        topic_type=row.topic_type, topic_id=row.topic_id, seq=row.seq,
        actor_id=row.actor_id, actor_kind=row.actor_kind,
        audience=list(row.audience or []), changed_at=row.changed_at,
    )


class PgLiveRepository(LiveRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def append(self, event: LiveEvent) -> LiveEvent:
        # In a savepoint, so a failure here (the table missing on a database
        # that has not migrated yet) is undone without taking the change it
        # describes with it; the caller treats this write as best-effort.
        # Committed at once, like every repository here: the stream must not
        # announce a change before it is visible, nor sit on one until the
        # request ends.
        async with self._session.begin_nested():
            model = LiveEventModel(
                topic_type=event.topic_type, topic_id=event.topic_id,
                entity_type=event.entity_type, entity_id=event.entity_id,
                action=event.action, part=event.part, actor_id=event.actor_id,
                actor_kind=event.actor_kind, client_id=event.client_id,
                audience=list(event.audience),
            )
            self._session.add(model)
            await self._session.flush()
            event.seq, event.created_at = model.seq, model.created_at
            if event.entity_type in TRACKED_TYPES:
                await self._track(event)
            await self._session.execute(
                text("SELECT pg_notify(:channel, :seq)"),
                {"channel": CHANNEL, "seq": str(event.seq)},
            )
        await self._session.commit()
        return event

    async def _track(self, event: LiveEvent) -> None:
        if event.action == "deleted":
            # A deleted project takes its queries' and plots' marks with it.
            if event.entity_type == event.topic_type:
                await self._session.execute(delete(LiveEntityChangeModel).where(
                    LiveEntityChangeModel.topic_type == event.topic_type,
                    LiveEntityChangeModel.topic_id == event.topic_id,
                ))
            await self._session.execute(delete(LiveEntityChangeModel).where(
                LiveEntityChangeModel.entity_type == event.entity_type,
                LiveEntityChangeModel.entity_id == event.entity_id,
            ))
            return
        values = {
            "topic_type": event.topic_type, "topic_id": event.topic_id,
            "seq": event.seq, "actor_id": event.actor_id, "actor_kind": event.actor_kind,
            "audience": list(event.audience), "changed_at": event.created_at,
        }
        await self._session.execute(
            pg_insert(LiveEntityChangeModel)
            .values(entity_type=event.entity_type, entity_id=event.entity_id, **values)
            .on_conflict_do_update(index_elements=["entity_type", "entity_id"], set_=values)
        )

    async def since(self, seq: int, limit: int) -> list[LiveEvent]:
        result = await self._session.execute(
            select(LiveEventModel).where(LiveEventModel.seq > seq)
            .order_by(LiveEventModel.seq).limit(limit)
        )
        return [to_event(r) for r in result.scalars()]

    async def bounds(self) -> tuple[int, int]:
        lo, hi = (await self._session.execute(
            select(func.min(LiveEventModel.seq), func.max(LiveEventModel.seq))
        )).one()
        return (lo - 1, hi) if lo is not None else (0, 0)

    async def changes_for(self, user_id: str, topic_types: list[str],
                          limit: int) -> list[EntityChange]:
        result = await self._session.execute(
            select(LiveEntityChangeModel)
            .where(LiveEntityChangeModel.topic_type.in_(topic_types),
                   LiveEntityChangeModel.audience.contains([user_id]))
            .order_by(LiveEntityChangeModel.seq.desc()).limit(limit)
        )
        return [_change(r) for r in result.scalars()]

    async def seen(self, user_id: str, keys: list[tuple[str, str]]) -> dict[tuple[str, str], int]:
        if not keys:
            return {}
        result = await self._session.execute(
            select(LiveSeenMarkModel.entity_type, LiveSeenMarkModel.entity_id,
                   LiveSeenMarkModel.seen_seq)
            .where(LiveSeenMarkModel.user_id == user_id,
                   tuple_(LiveSeenMarkModel.entity_type, LiveSeenMarkModel.entity_id).in_(keys))
        )
        return {(t, i): s for t, i, s in result}

    async def mark_seen(self, user_id: str, keys: list[tuple[str, str]]) -> None:
        if not keys:
            return
        changes = (await self._session.execute(
            select(LiveEntityChangeModel.entity_type, LiveEntityChangeModel.entity_id,
                   LiveEntityChangeModel.seq)
            .where(tuple_(LiveEntityChangeModel.entity_type,
                          LiveEntityChangeModel.entity_id).in_(keys))
        )).all()
        for entity_type, entity_id, seq in changes:
            stmt = pg_insert(LiveSeenMarkModel).values(
                user_id=user_id, entity_type=entity_type, entity_id=entity_id, seen_seq=seq)
            await self._session.execute(stmt.on_conflict_do_update(
                index_elements=["user_id", "entity_type", "entity_id"],
                set_={"seen_seq": func.greatest(LiveSeenMarkModel.seen_seq,
                                                stmt.excluded.seen_seq),
                      "seen_at": datetime.now(timezone.utc)},
            ))
        await self._session.commit()

    async def forget_user(self, user_id: str) -> None:
        params = {"uid": user_id}
        for stmt in (
            "DELETE FROM live_events WHERE actor_id = CAST(:uid AS uuid)",
            "UPDATE live_events SET audience = array_remove(audience, CAST(:uid AS text)) "
            "WHERE audience @> ARRAY[CAST(:uid AS text)]",
            "UPDATE live_entity_changes SET actor_id = NULL WHERE actor_id = CAST(:uid AS uuid)",
            "UPDATE live_entity_changes SET audience = array_remove(audience, CAST(:uid AS text)) "
            "WHERE audience @> ARRAY[CAST(:uid AS text)]",
        ):
            await self._session.execute(text(stmt), params)
