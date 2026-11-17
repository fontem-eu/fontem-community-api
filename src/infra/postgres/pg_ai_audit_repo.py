"""The AI audit record in Postgres: written by the assistant, read by administrators.

`PgAuditStore` writes (src/assistant/audit_log.py), each record on a session of
its own: the turn's request session may be rolled back or already closed when the
record is written, and the record must not share its fate.

`PgAiAuditRepository` reads, on the request's session, for the admin view.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import delete, or_, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.domain.ai_audit import (
    MODEL_RAN, AiAuditCursor, AiAuditFilter, AiInteraction, fill_days,
)
from src.infra.postgres.models import AiInteractionModel, UserModel
from src.repositories.ai_audit_repository import AiAuditRepository


class PgAuditStore:
    """Writes records, each on a session of its own."""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        self._factory = factory

    async def add(self, row: dict) -> None:
        async with self._factory() as session:
            session.add(AiInteractionModel(**row))
            await session.commit()

    async def purge_before(self, cutoff: datetime) -> int:
        async with self._factory() as session:
            result = await session.execute(
                delete(AiInteractionModel).where(AiInteractionModel.created_at < cutoff))
            await session.commit()
            return result.rowcount or 0


def _like(words: str) -> str:
    escaped = words.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _interaction(row: AiInteractionModel, email: str | None, name: str | None) -> AiInteraction:
    return AiInteraction(
        id=row.id, created_at=row.created_at, finished_at=row.finished_at,
        surface=row.surface, asker=row.asker, user_id=row.user_id,
        user_email=email, user_name=name, question=row.question,
        details=dict(row.details or {}), reply=row.reply, tools=list(row.tools or []),
        model=row.model, locale=row.locale, tokens_in=row.tokens_in,
        tokens_out=row.tokens_out, tokens_cached=row.tokens_cached,
        cost_micro_eur=row.cost_micro_eur or 0, duration_ms=row.duration_ms,
        status=row.status, error=row.error, conversation_key=row.conversation_key,
        answer_id=row.answer_id, ask_id=row.ask_id,
    )


_MODEL_RAN = "status IN ('" + "', '".join(MODEL_RAN) + "')"

_TOTALS = text(f"""
SELECT count(*) AS interactions,
       count(*) FILTER (WHERE asker = 'visitor') AS visitors,
       count(*) FILTER (WHERE asker = 'user') AS signed_in,
       count(DISTINCT user_id) AS users,
       coalesce(sum(cost_micro_eur), 0) AS cost_micro_eur,
       coalesce(sum(tokens_in), 0) AS tokens_in,
       coalesce(sum(tokens_out), 0) AS tokens_out,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms)
           FILTER (WHERE {_MODEL_RAN}) AS p50_ms,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
           FILTER (WHERE {_MODEL_RAN}) AS p95_ms
FROM ai_interactions WHERE created_at >= :since
""")

_GROUPED = {
    "by_surface": text("SELECT surface AS k, count(*) AS n FROM ai_interactions "
                       "WHERE created_at >= :since GROUP BY surface"),
    "by_status": text("SELECT status AS k, count(*) AS n FROM ai_interactions "
                      "WHERE created_at >= :since GROUP BY status"),
}

_BY_DAY = text("""
SELECT (created_at AT TIME ZONE 'UTC')::date AS day,
       count(*) AS interactions,
       count(*) FILTER (WHERE surface = 'chat') AS chat,
       count(*) FILTER (WHERE surface = 'ask') AS ask,
       count(*) FILTER (WHERE surface = 'ask_revision') AS ask_revision,
       count(*) FILTER (WHERE asker = 'visitor') AS visitor,
       count(*) FILTER (WHERE asker = 'user') AS "user",
       count(*) FILTER (WHERE status = 'error') AS errors,
       coalesce(sum(cost_micro_eur), 0) AS cost_micro_eur
FROM ai_interactions WHERE created_at >= :since
GROUP BY 1 ORDER BY 1
""")

_BY_MODEL = text(f"""
SELECT model, count(*) AS interactions, coalesce(sum(cost_micro_eur), 0) AS cost_micro_eur,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms)
           FILTER (WHERE {_MODEL_RAN}) AS p50_ms
FROM ai_interactions WHERE created_at >= :since AND model IS NOT NULL
GROUP BY model ORDER BY interactions DESC, model
""")


def _ms(value) -> int | None:
    return None if value is None else int(round(float(value)))


class PgAiAuditRepository(AiAuditRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def _select(self):
        return (select(AiInteractionModel, UserModel.email, UserModel.name)
                .outerjoin(UserModel, UserModel.id == AiInteractionModel.user_id))

    async def page(self, flt: AiAuditFilter, *, before: AiAuditCursor | None,
                   limit: int) -> list[AiInteraction]:
        rec = AiInteractionModel
        query = self._select()
        for column, value in ((rec.surface, flt.surface), (rec.asker, flt.asker),
                              (rec.status, flt.status), (rec.user_id, flt.user_id)):
            if value is not None:
                query = query.where(column == value)
        if flt.text:
            pattern = _like(flt.text)
            query = query.where(or_(rec.question.ilike(pattern, escape="\\"),
                                    rec.reply.ilike(pattern, escape="\\")))
        if before is not None:
            query = query.where(tuple_(rec.created_at, rec.id) < (before.created_at, before.id))
        query = query.order_by(rec.created_at.desc(), rec.id.desc()).limit(limit)
        rows = (await self._session.execute(query)).all()
        return [_interaction(row, email, name) for row, email, name in rows]

    async def get(self, interaction_id: str) -> AiInteraction | None:
        query = self._select().where(AiInteractionModel.id == interaction_id)
        found = (await self._session.execute(query)).first()
        return _interaction(*found) if found else None

    async def summary(self, *, since: datetime) -> dict:
        params = {"since": since}
        totals = dict((await self._session.execute(_TOTALS, params)).mappings().one())
        for key, query in _GROUPED.items():
            totals[key] = {r.k: r.n for r in (await self._session.execute(query, params)).all()}
        totals["p50_ms"], totals["p95_ms"] = _ms(totals["p50_ms"]), _ms(totals["p95_ms"])
        for key in ("cost_micro_eur", "tokens_in", "tokens_out"):
            totals[key] = int(totals[key])
        days = [dict(r) for r in (await self._session.execute(_BY_DAY, params)).mappings().all()]
        for day in days:
            day["cost_micro_eur"] = int(day["cost_micro_eur"])
        models = [{"model": r.model, "interactions": r.interactions,
                   "cost_micro_eur": int(r.cost_micro_eur), "p50_ms": _ms(r.p50_ms)}
                  for r in (await self._session.execute(_BY_MODEL, params)).all()]
        return {"totals": totals,
                "by_day": fill_days(days, since, datetime.now(timezone.utc)),
                "by_model": models}
