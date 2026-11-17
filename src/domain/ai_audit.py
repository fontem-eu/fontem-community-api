"""The administrators' view of what the assistant was asked and what it said.

How the records are kept is src/assistant/audit_log.py; this is how they are
read: one interaction at a time, a page of them newest first, and a summary
over a number of days.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

#: How many interactions one page returns at most.
MAX_PAGE_SIZE = 200
#: How far back a summary may look.
SUMMARY_MAX_DAYS = 365
#: Statuses where a model ran, which are the ones timings describe.
MODEL_RAN = ("ok", "empty", "error")


# One field per column of the record, plus who the asker was.
@dataclass(frozen=True)
class AiInteraction:  # pylint: disable=too-many-instance-attributes
    id: str
    created_at: datetime
    finished_at: datetime | None
    surface: str
    asker: str
    user_id: str | None
    user_email: str | None
    user_name: str | None
    question: str
    details: dict
    reply: str
    tools: list
    model: str | None
    locale: str | None
    tokens_in: int | None
    tokens_out: int | None
    tokens_cached: int | None
    cost_micro_eur: int
    duration_ms: int | None
    status: str
    error: str
    conversation_key: str | None
    answer_id: str | None
    ask_id: str | None


@dataclass(frozen=True)
class AiAuditFilter:
    """Which interactions a page lists. Every field narrows; None is any."""
    surface: str | None = None
    asker: str | None = None
    status: str | None = None
    user_id: str | None = None
    #: Words to find in the question or the reply.
    text: str | None = None


@dataclass(frozen=True)
class AiAuditCursor:
    """Where the next page starts: after this interaction, newest first."""
    created_at: datetime
    id: str

    def encode(self) -> str:
        return f"{self.created_at.isoformat()}|{self.id}"

    @staticmethod
    def decode(value: str) -> AiAuditCursor | None:
        """None for anything that is not a cursor this API handed out."""
        at, _, ident = value.partition("|")
        if not ident:
            return None
        try:
            return AiAuditCursor(datetime.fromisoformat(at), ident)
        except ValueError:
            return None


#: The per-day counters of a summary, zero on a day without interactions.
DAY_FIELDS = ("interactions", "chat", "ask", "ask_revision", "visitor", "user", "errors",
              "cost_micro_eur")


def fill_days(days: list[dict], since: datetime, now: datetime) -> list[dict]:
    """Every UTC day from `since` to `now`, in order, each with its counters
    (zero where nothing happened) and its date as YYYY-MM-DD. A chart of the
    days that had interactions would draw a quiet week as a straight line."""
    have = {d["day"].isoformat() if hasattr(d["day"], "isoformat") else str(d["day"]): d
            for d in days}
    out = []
    day, last = since.date(), now.date()
    while day <= last:
        key = day.isoformat()
        found = have.get(key, {})
        out.append({"day": key, **{f: int(found.get(f, 0) or 0) for f in DAY_FIELDS}})
        day = date.fromordinal(day.toordinal() + 1)
    return out


def percentile_cont(values: list[float], fraction: float) -> float | None:
    """Postgres's percentile_cont: linear interpolation between the closest
    ranks. None for no values. The in-memory twin uses it so both agree."""
    if not values:
        return None
    ordered = sorted(values)
    position = fraction * (len(ordered) - 1)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)
