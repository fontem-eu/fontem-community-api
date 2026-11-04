"""What a signed-in user's turns may cost us: two euros a day, by default.

A turn on a hosted model spends real money, and signed-in users have no other
limit. This counts what each one cost, from the tokens the provider reports, per
UTC day in Postgres, and refuses the next turn once the day's cap is reached.

Not counted: a user's own key (their money) and the local models (no money).
Visitors have no account to count against, and have src/ask/allowance.py instead.

A turn is admitted on what was spent before it, so the day's last turn can go over
by what it costs. Cutting an answer off to save a few cents would lose both.
A turn the reader stops halfway reports no usage and isn't counted; that is a gap
for someone gaming their own limit, not a way for the bill to run away by accident.
"""
from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.assistant import local_models
from src.assistant.tokens import TokenUsage
from src.infra.postgres.models import AssistDailySpendModel

logger = logging.getLogger(__name__)

CAP_ENV = "ASSIST_DAILY_SPEND_CAP_EUR"
DEFAULT_CAP_EUR = 2.0

#: Nebius bills in dollars. Fixed and rounded: this is a limit, not an invoice.
EUR_PER_USD = 0.9

#: Long enough to look back on, and no reason to keep it longer.
KEPT_DAYS = 31

_MICRO = 1_000_000


def cap_micro_eur() -> int:
    """The daily cap. An unreadable value falls back to the default: a typo in a
    values file must not take the limit off, or set it to nothing."""
    try:
        eur = float(os.environ.get(CAP_ENV) or DEFAULT_CAP_EUR)
    except ValueError:
        logger.error("%s is not a number; using %s", CAP_ENV, DEFAULT_CAP_EUR)
        eur = DEFAULT_CAP_EUR
    return int(eur * _MICRO)


def cost_micro_eur(model: local_models.LocalModel, usage: TokenUsage) -> int:
    """What a turn cost us. `input_tokens` includes the cached ones, which are
    billed at their own rate: on a many-step turn they are most of the input."""
    if model.price_usd is None:
        return 0
    per_input, per_cached, per_output = model.price_usd
    cached = min(usage.cached_tokens, usage.input_tokens)
    usd_per_million = ((usage.input_tokens - cached) * per_input
                       + cached * per_cached
                       + usage.output_tokens * per_output)
    return int(usd_per_million * EUR_PER_USD)


def billed_model(credential, model_id: str | None) -> local_models.LocalModel | None:
    """The model whose tokens we pay for on this turn, if any."""
    if credential:
        return None
    model = local_models.resolve(model_id)
    return model if model.price_usd is not None else None


def spend_cap_refusal(reset_at: datetime) -> HTTPException:
    """The 429 a turn over the cap gets. Its `reason` tells a client this from a
    visitor's spent allowance, which offers signing in as the way out."""
    return HTTPException(status_code=429, detail={
        "reason": "spend_cap",
        "message": "You have reached today's limit for AI answers.",
        "reset_at": int(reset_at.timestamp()),
    })


def _now() -> datetime:
    return datetime.now(timezone.utc)


class SpendRepository:
    """Each user's spend per day, in Postgres."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def spent_on(self, user_id: str, day: date) -> int:
        result = await self._session.execute(
            select(AssistDailySpendModel.micro_eur).where(
                AssistDailySpendModel.user_id == user_id,
                AssistDailySpendModel.day == day))
        return result.scalar_one_or_none() or 0

    async def add(self, user_id: str, day: date, micro_eur: int) -> None:
        """Atomic: two turns finishing together both count."""
        stmt = insert(AssistDailySpendModel).values(
            user_id=user_id, day=day, micro_eur=micro_eur)
        # In a savepoint: this session is the turn's, and a failure here must leave
        # it usable for what the turn still has to write.
        async with self._session.begin_nested():
            await self._session.execute(stmt.on_conflict_do_update(
                index_elements=[AssistDailySpendModel.user_id, AssistDailySpendModel.day],
                set_={"micro_eur": func.coalesce(AssistDailySpendModel.micro_eur, 0)
                      + stmt.excluded.micro_eur}))

    async def forget_before(self, user_id: str, day: date) -> None:
        await self._session.execute(delete(AssistDailySpendModel).where(
            AssistDailySpendModel.user_id == user_id,
            AssistDailySpendModel.day < day))

    async def commit(self) -> None:
        await self._session.commit()


class DailySpend:
    """A user's spend today: whether a turn may start, and charging one."""

    def __init__(self, repo: SpendRepository, cap: int | None = None, now=_now) -> None:
        self._repo = repo
        self._cap = cap_micro_eur() if cap is None else cap
        self._now = now

    async def refusal(self, user_id: str, credential, model_id: str | None) -> datetime | None:
        """When this user may ask again, if the turn must be refused. None when
        it may start: it costs us nothing, or today's cap isn't reached."""
        if billed_model(credential, model_id) is None:
            return None
        now = self._now()
        if await self._repo.spent_on(user_id, now.date()) < self._cap:
            return None
        return datetime.combine(now.date() + timedelta(days=1), datetime.min.time(),
                                tzinfo=timezone.utc)

    async def charge(self, user_id: str, credential, model_id: str | None,
                     usage: TokenUsage) -> None:
        """Count a finished turn. A failure here is logged and swallowed: the
        reader has their answer, and the worst outcome is a turn left uncounted."""
        model = billed_model(credential, model_id)
        if model is None:
            return
        cost = cost_micro_eur(model, usage)
        if cost <= 0:
            return
        today = self._now().date()
        try:
            await self._repo.add(user_id, today, cost)
            await self._repo.forget_before(user_id, today - timedelta(days=KEPT_DAYS))
            await self._repo.commit()
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("could not count a turn's cost for user %s", user_id)
