"""An in-memory AskRepository for unit tests (src/ask/repository.py)."""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from src.infra.postgres.models import AskQueryModel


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
