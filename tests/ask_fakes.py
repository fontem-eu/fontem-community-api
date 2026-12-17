"""In-memory stand-ins for the ask service's stores and its question check."""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from src.ask.question_check import CheckUnavailable
from src.infra.postgres.models import AnswerModel, AnswerRevisionModel, AskQueryModel
from src.services.discussion_moderation import ModerationResult


class InMemoryAskRepository:
    """The same surface, in memory, for unit tests."""

    def __init__(self) -> None:
        self.rows: dict[str, AskQueryModel] = {}
        self.commits = 0

    async def create(self, **fields) -> AskQueryModel:
        defaults = {"quote": "", "source_url": "", "answer": "", "verdicts": [], "gaps": [],
                    "grounding": {}, "charts": [], "status": "routed",
                    "created_at": datetime.now(timezone.utc)}
        row = AskQueryModel(**{**defaults, **fields})
        row.id = row.id or str(uuid4())
        self.rows[row.id] = row
        return row

    async def get(self, ask_id: str) -> AskQueryModel | None:
        return self.rows.get(ask_id)

    async def finish(self, ask_id: str, **fields) -> None:
        row = self.rows.get(ask_id)
        if row is None:
            return
        for key, value in fields.items():
            setattr(row, key, value)
        row.finished_at = datetime.now(timezone.utc)

    async def recent_for_user(self, user_id: str, limit: int = 20) -> list[AskQueryModel]:
        rows = [r for r in self.rows.values() if r.user_id == user_id]
        return sorted(rows, key=lambda r: r.created_at, reverse=True)[:limit]

    async def commit(self) -> None:
        self.commits += 1


class InMemoryAnswerRepository:
    """src/ask/answers.py AnswerRepository, in memory."""

    def __init__(self) -> None:
        self.answers: dict[str, AnswerModel] = {}
        self.revs: dict[tuple[str, int], AnswerRevisionModel] = {}
        self.commits = 0

    async def create(self, **fields) -> AnswerModel:
        now = datetime.now(timezone.utc)
        defaults = {"quote": "", "source_url": "", "visibility": "private",
                    "status": "answering", "revision": 0, "summary": "", "check_reason": "",
                    "check_categories": [], "removed_reason": "", "reviewable": True,
                    "created_at": now,
                    "updated_at": now}
        row = AnswerModel(**{**defaults, **fields})
        row.id = row.id or str(uuid4())
        self.answers[row.id] = row
        return row

    async def get(self, answer_id: str) -> AnswerModel | None:
        return self.answers.get(answer_id)

    async def add_revision(self, answer: AnswerModel, **fields) -> AnswerRevisionModel:
        rev = AnswerRevisionModel(answer_id=answer.id, n=answer.revision + 1,
                                  created_at=datetime.now(timezone.utc), **fields)
        self.revs[(answer.id, rev.n)] = rev
        answer.revision = rev.n
        answer.updated_at = datetime.now(timezone.utc)
        return rev

    async def revision(self, answer_id: str, n: int) -> AnswerRevisionModel | None:
        return self.revs.get((answer_id, n))

    async def revisions(self, answer_id: str) -> list[AnswerRevisionModel]:
        return sorted((r for (a, _), r in self.revs.items() if a == answer_id),
                      key=lambda r: r.n)

    async def owned(self, owner_id: str, limit: int, before=None) -> list[AnswerModel]:
        rows = [a for a in self.answers.values() if a.owner_id == owner_id and a.revision > 0
                and (before is None or a.updated_at < before)]
        return sorted(rows, key=lambda a: a.updated_at, reverse=True)[:limit]

    async def of_visitor(self, key_hash: str, limit: int, before=None) -> list[AnswerModel]:
        rows = [a for a in self.answers.values()
                if a.visitor_key_hash == key_hash and a.owner_id is None and a.revision > 0
                and (before is None or a.updated_at < before)]
        return sorted(rows, key=lambda a: a.updated_at, reverse=True)[:limit]

    async def anonymous(self, limit: int, before=None) -> list[AnswerModel]:
        rows = [a for a in self.answers.values() if a.owner_id is None and a.revision > 0
                and (before is None or a.created_at < before)]
        return sorted(rows, key=lambda a: a.created_at, reverse=True)[:limit]

    async def claim(self, key_hash: str, owner_id: str) -> int:
        rows = [a for a in self.answers.values()
                if a.visitor_key_hash == key_hash and a.owner_id is None]
        for row in rows:
            row.owner_id, row.visitor_key_hash = owner_id, None
        return len(rows)

    async def with_visibility(self, visibility: str, limit: int, before=None,
                              exclude_owner=None) -> list[AnswerModel]:
        rows = [a for a in self.answers.values()
                if a.visibility == visibility and a.revision > 0
                and (exclude_owner is None or a.owner_id != exclude_owner)
                and (before is None or (a.published_at or a.created_at) < before)]
        return sorted(rows, key=lambda a: a.published_at or a.created_at, reverse=True)[:limit]

    async def public_index(self, limit: int = 10_000):
        return [(a.id, a.updated_at) for a in await self.with_visibility("public", limit)]

    async def delete(self, answer_id: str) -> None:
        self.answers.pop(answer_id, None)
        for key in [k for k in self.revs if k[0] == answer_id]:
            del self.revs[key]

    async def touch(self, answer: AnswerModel) -> None:
        answer.updated_at = datetime.now(timezone.utc)

    async def commit(self) -> None:
        self.commits += 1


class InMemorySpendRepository:
    """src/assistant/spending.py SpendRepository, in memory."""

    def __init__(self, spent=None, fails=False) -> None:
        self.spent = dict(spent or {})
        self.fails = fails
        self.forgotten: list = []
        self.commits = 0

    async def spent_on(self, user_id, day):
        return self.spent.get((user_id, day), 0)

    async def add(self, user_id, day, micro_eur):
        if self.fails:
            raise RuntimeError("database gone")
        key = (user_id, day)
        self.spent[key] = self.spent.get(key, 0) + micro_eur

    async def forget_before(self, user_id, day):
        self.forgotten.append((user_id, day))

    async def commit(self):
        self.commits += 1


class InMemoryAllowanceRepository:
    """src/ask/allowance.py AllowanceRepository, in memory."""

    def __init__(self) -> None:
        self.spends: list[tuple[str, str, datetime]] = []
        self.commits = 0

    async def hold(self, subject: str) -> None:
        del subject

    async def spent_since(self, subject: str, since: datetime) -> list[datetime]:
        return [at for who, _, at in self.spends if who == subject and at > since]

    async def add(self, subject: str, kind: str, at: datetime) -> None:
        self.spends.append((subject, kind, at))

    async def forget_before(self, before: datetime) -> None:
        self.spends = [row for row in self.spends if row[2] >= before]

    async def commit(self) -> None:
        self.commits += 1


class FakeCheck:
    """The question check, scripted: a verdict per call (default ok), or an
    outage."""

    def __init__(self, verdict: str = "ok", reason: str = "", unavailable: bool = False) -> None:
        self.verdict = verdict
        self.reason = reason
        self.unavailable = unavailable
        self.calls: list[tuple[str, str, str]] = []

    async def check(self, question: str, quote: str = "", feedback: str = "") -> ModerationResult:
        self.calls.append((question, quote, feedback))
        if self.unavailable:
            raise CheckUnavailable("down")
        return ModerationResult(self.verdict, ["bad_faith"] if self.verdict != "ok" else [],
                                self.reason if self.verdict != "ok" else "", model="fake")
