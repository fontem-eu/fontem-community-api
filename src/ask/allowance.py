"""What a visitor may ask: three a day, ten a week, twenty a month.

Signed-in users have no quota. A visitor spends one for each question that gets
an answer and one for each new version they ask for; a lookup costs nothing.

Counted in Postgres per address, over rolling windows, so three pods are one
allowance and a deploy forgives nothing. The address is kept only as a keyed hash
(`subject_of`), and only for as long as the longest window.
"""
from __future__ import annotations

import hashlib
import hmac
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.rate_limit import scaled_count
from src.infra.postgres.models import AskAllowanceSpendModel

DEFAULT_LIMITS = "3,10,20"
_LENGTHS = (("day", timedelta(days=1)), ("week", timedelta(days=7)), ("month", timedelta(days=30)))

QUESTION, REVISION = "question", "revision"


@dataclass(frozen=True)
class Window:
    name: str
    length: timedelta
    limit: int


def windows_from_env() -> tuple[Window, ...]:
    """The windows, from ASK_ANON_LIMITS ("day,week,month"), scaled like every
    other limit: testing, staging and dast are one e2e suite from one address."""
    raw = os.environ.get("ASK_ANON_LIMITS") or DEFAULT_LIMITS
    limits = [int(part) for part in raw.split(",")]
    return tuple(Window(name, length, scaled_count(limit))
                 for (name, length), limit in zip(_LENGTHS, limits, strict=True))


def subject_of(address: str, key: str) -> str:
    """The address as it is kept: a hash nobody can reverse without the key."""
    return hmac.new(key.encode(), address.encode(), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class AllowanceStatus:
    """Where a visitor stands. `window` is the one that binds: the first with
    least left, or, when spent, the spent one that frees up last."""
    window: Window
    remaining: int
    reset_at: datetime | None
    windows: tuple[tuple[Window, int], ...]

    @property
    def spent(self) -> bool:
        return self.remaining <= 0

    def as_dict(self) -> dict:
        return {
            "window": self.window.name,
            "limit": self.window.limit,
            "remaining": self.remaining,
            "reset_at": int(self.reset_at.timestamp()) if self.reset_at else None,
            "windows": [{"window": w.name, "limit": w.limit, "remaining": left}
                        for w, left in self.windows],
        }


def status_from(times: list[datetime], windows: tuple[Window, ...],
                now: datetime) -> AllowanceStatus:
    """Where a visitor stands, given when they spent (any order)."""
    rows = []
    for window in windows:
        inside = sorted(t for t in times if t > now - window.length)
        left = max(0, window.limit - len(inside))
        # A slot frees when the spend that used the last of it leaves the window.
        frees = inside[len(inside) - window.limit] + window.length if not left else None
        rows.append((window, left, frees))
    spent = [row for row in rows if not row[1]]
    if spent:
        window, left, frees = max(spent, key=lambda row: row[2])
    else:
        window, left, frees = min(rows, key=lambda row: row[1])
    return AllowanceStatus(window, left, frees, tuple((w, n) for w, n, _ in rows))


class AllowanceRepository:
    """The spends, in Postgres."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def hold(self, subject: str) -> None:
        """One spend at a time per subject, until the transaction ends: two tabs
        at once must not both take the last one."""
        await self._session.execute(
            select(func.pg_advisory_xact_lock(func.hashtextextended(subject, 0))))

    async def spent_since(self, subject: str, since: datetime) -> list[datetime]:
        result = await self._session.execute(
            select(AskAllowanceSpendModel.spent_at).where(
                AskAllowanceSpendModel.subject == subject,
                AskAllowanceSpendModel.spent_at > since))
        return list(result.scalars())

    async def add(self, subject: str, kind: str, at: datetime) -> None:
        self._session.add(AskAllowanceSpendModel(subject=subject, kind=kind, spent_at=at))
        await self._session.flush()

    async def forget_before(self, before: datetime) -> None:
        await self._session.execute(
            delete(AskAllowanceSpendModel).where(AskAllowanceSpendModel.spent_at < before))

    async def commit(self) -> None:
        await self._session.commit()


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Allowance:
    """A visitor's allowance: what is left of it, and spending it."""

    def __init__(self, repo: AllowanceRepository, windows: tuple[Window, ...] | None = None,
                 now=_now) -> None:
        self._repo = repo
        self._windows = windows or windows_from_env()
        self._now = now

    @property
    def _longest(self) -> timedelta:
        return max(w.length for w in self._windows)

    async def status(self, subject: str) -> AllowanceStatus:
        now = self._now()
        times = await self._repo.spent_since(subject, now - self._longest)
        return status_from(times, self._windows, now)

    async def spend(self, subject: str, kind: str) -> AllowanceStatus | None:
        """Spend one. None when it was spent; otherwise nothing was taken, and
        this is the status to refuse with."""
        now = self._now()
        await self._repo.hold(subject)
        times = await self._repo.spent_since(subject, now - self._longest)
        status = status_from(times, self._windows, now)
        if status.spent:
            await self._repo.commit()
            return status
        await self._repo.add(subject, kind, now)
        await self._repo.forget_before(now - self._longest)
        await self._repo.commit()
        return None
