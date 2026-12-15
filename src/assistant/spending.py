"""What the assistant's turns may cost us: two euros a day per signed-in user,
and one euro a day for every signed-out visitor together, by default.

A turn on a hosted model spends real money, and signed-in users have no other
limit. This counts what each one cost, from the tokens the provider reports, per
UTC day in Postgres, and refuses the next turn once the day's cap is reached.

Signed-out chat turns have no account to count against. Since 2026-11-17 they run
on the hosted model too (they were on a free local one), so they are counted
together, against one cap of their own (`VisitorSpend`): an address can be
limited (src/api/rate_limit.py), but addresses are cheap, and this is the number
that bounds the bill. Their search-bar answers have src/ask/allowance.py.

Not counted: a user's own key (their money) and models that cost nothing.

A turn is admitted on what was spent before it, so the day's last turn can go over
by what it costs. Cutting an answer off to save a few cents would lose both.
A turn the reader stops halfway reports no usage and isn't counted; that is a gap
for someone gaming their own limit, not a way for the bill to run away by accident.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.assistant import local_models, mock_llm
from src.assistant.tokens import TokenUsage
from src.infra.postgres.models import AssistDailySpendModel, AssistVisitorSpendModel

logger = logging.getLogger(__name__)

CAP_ENV = "ASSIST_DAILY_SPEND_CAP_EUR"
DEFAULT_CAP_EUR = 2.0

#: Every signed-out visitor's chat turns together, per UTC day. With read-only tools
#: a turn cost 0.05 to 1.2 cents, 0.4 on average (evals, 2026-11-18): some 250 turns.
VISITOR_CAP_ENV = "ASSIST_VISITOR_DAILY_CAP_EUR"
DEFAULT_VISITOR_CAP_EUR = 1.0

#: Who the visitors' spend is counted against: all of them, as one.
VISITORS = "visitors"

#: The hosted provider bills in dollars. Fixed and rounded: this is a limit, not an
#: invoice.
EUR_PER_USD = 0.9

#: Long enough to look back on, and no reason to keep it longer.
KEPT_DAYS = 31

_MICRO = 1_000_000


def cap_micro_eur(env: str = CAP_ENV, default: float = DEFAULT_CAP_EUR) -> int:
    """A daily cap. An unreadable value falls back to the default: a typo in a
    values file must not take the limit off, or set it to nothing."""
    try:
        eur = float(os.environ.get(env) or default)
    except ValueError:
        logger.error("%s is not a number; using %s", env, default)
        eur = default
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
    """The model whose tokens we pay for on this turn, if any.

    The scripted e2e model is free where it exists. It is in no price list, so
    `resolve` would otherwise read it as the default, DeepSeek: the e2e accounts
    would be refused at a cap they never spent, and charged for any tokens the
    script reports. Where it does not exist, the id does fall back to DeepSeek,
    and that turn is billed like any other.
    """
    if credential:
        return None
    if (model_id or "").strip().lower() == mock_llm.MOCK_MODEL_ID and mock_llm.enabled():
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


def visitor_cap_refusal(reset_at: datetime) -> HTTPException:
    """The 429 a signed-out turn gets once the visitors' cap is spent. Signing in
    is the way on: a person's turns count against their own cap instead."""
    return HTTPException(status_code=429, detail={
        "reason": "visitor_cap",
        "message": ("The assistant has reached today's limit for signed-out "
                    "visitors. Sign in to keep asking."),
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


class VisitorSpendRepository:
    """The visitors' spend per day, in Postgres: one row a day for all of them.

    Shaped like SpendRepository so DailySpend can count it; the subject is always
    VISITORS, so the argument is not stored.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def spent_on(self, _subject: str, day: date) -> int:
        result = await self._session.execute(
            select(AssistVisitorSpendModel.micro_eur).where(AssistVisitorSpendModel.day == day))
        return result.scalar_one_or_none() or 0

    async def add(self, _subject: str, day: date, micro_eur: int) -> None:
        """Atomic: visitors' turns finishing together all count."""
        stmt = insert(AssistVisitorSpendModel).values(day=day, micro_eur=micro_eur)
        async with self._session.begin_nested():
            await self._session.execute(stmt.on_conflict_do_update(
                index_elements=[AssistVisitorSpendModel.day],
                set_={"micro_eur": func.coalesce(AssistVisitorSpendModel.micro_eur, 0)
                      + stmt.excluded.micro_eur}))

    async def forget_before(self, _subject: str, day: date) -> None:
        await self._session.execute(delete(AssistVisitorSpendModel).where(
            AssistVisitorSpendModel.day < day))

    async def commit(self) -> None:
        await self._session.commit()


class VisitorSpend(DailySpend):
    """Every signed-out visitor's chat turns, together, against one daily cap."""

    def __init__(self, repo, cap: int | None = None, now=_now) -> None:
        super().__init__(repo, cap_micro_eur(VISITOR_CAP_ENV, DEFAULT_VISITOR_CAP_EUR)
                         if cap is None else cap, now)

    async def refusal_for(self, model_id: str | None) -> datetime | None:
        """When visitors may ask again, if today's cap is spent; None otherwise."""
        return await self.refusal(VISITORS, None, model_id)

    async def charge_for(self, model_id: str | None, usage: TokenUsage) -> None:
        await self.charge(VISITORS, None, model_id, usage)


@dataclass(frozen=True)
class Spending:
    """What turns cost us, counted twice over: each signed-in person against their
    own cap, and every signed-out visitor together against theirs. Either may be
    None where nothing is counted (tests, a deployment without the database)."""

    people: DailySpend | None = None
    visitors: VisitorSpend | None = None
