"""The AI audit record in memory: the store the recorder writes to and the
repository the admin view reads, over one list.

Mirrors pg_ai_audit_repo exactly — newest first with ties by id, the same
filters, Postgres's percentile_cont — so the unit tests hold the contract the
SQL is integration-tested against.
"""
from __future__ import annotations

import dataclasses
import uuid
from datetime import datetime, timezone

from src.domain.ai_audit import (
    MODEL_RAN, AiAuditCursor, AiAuditFilter, AiInteraction, fill_days, percentile_cont,
)
from src.infra.memory.mem_user_repo import InMemoryUserRepository
from src.repositories.ai_audit_repository import AiAuditRepository

_DEFAULTS = {
    "finished_at": None, "user_id": None, "question": "", "details": {}, "reply": "",
    "tools": [], "model": None, "locale": None, "tokens_in": None, "tokens_out": None,
    "tokens_cached": None, "cost_micro_eur": 0, "duration_ms": None, "status": "ok",
    "error": "", "conversation_key": None, "answer_id": None, "ask_id": None,
}


def _ms(value: float | None) -> int | None:
    return None if value is None else int(round(value))


class InMemoryAiAudit(AiAuditRepository):
    """Both halves: `add`/`purge_before` (audit_log.AuditStore) and the reads."""

    def __init__(self, users: InMemoryUserRepository | None = None) -> None:
        self.rows: list[dict] = []
        self._users = users
        self.fails = False

    # ── the store ─────────────────────────────────────────────

    async def add(self, row: dict) -> None:
        if self.fails:
            raise RuntimeError("database gone")
        self.rows.append({**_DEFAULTS, "id": str(uuid.uuid4()),
                          "created_at": datetime.now(timezone.utc), **row})

    async def purge_before(self, cutoff: datetime) -> int:
        kept = [r for r in self.rows if r["created_at"] >= cutoff]
        gone = len(self.rows) - len(kept)
        self.rows = kept
        return gone

    # ── the reads ─────────────────────────────────────────────

    async def _interaction(self, row: dict) -> AiInteraction:
        user = await self._users.get_by_id(row["user_id"]) if (
            self._users and row["user_id"]) else None
        names = {f.name for f in dataclasses.fields(AiInteraction)}
        fields = {k: v for k, v in row.items() if k in names}
        return AiInteraction(**fields, user_email=user.email if user else None,
                             user_name=user.name if user else None)

    async def page(self, flt: AiAuditFilter, *, before: AiAuditCursor | None,
                   limit: int) -> list[AiInteraction]:
        def matches(row: dict) -> bool:
            for key in ("surface", "asker", "status", "user_id"):
                wanted = getattr(flt, key)
                if wanted is not None and row[key] != wanted:
                    return False
            if flt.text:
                words = flt.text.lower()
                if words not in row["question"].lower() and words not in row["reply"].lower():
                    return False
            return before is None or (row["created_at"], row["id"]) < (
                before.created_at, before.id)

        found = sorted((r for r in self.rows if matches(r)),
                       key=lambda r: (r["created_at"], r["id"]), reverse=True)
        return [await self._interaction(r) for r in found[:limit]]

    async def get(self, interaction_id: str) -> AiInteraction | None:
        row = next((r for r in self.rows if r["id"] == interaction_id), None)
        return await self._interaction(row) if row else None

    async def summary(self, *, since: datetime) -> dict:
        rows = [r for r in self.rows if r["created_at"] >= since]
        timed = [r["duration_ms"] for r in rows
                 if r["status"] in MODEL_RAN and r["duration_ms"] is not None]
        totals = {
            "interactions": len(rows),
            "visitors": sum(r["asker"] == "visitor" for r in rows),
            "signed_in": sum(r["asker"] == "user" for r in rows),
            "users": len({r["user_id"] for r in rows if r["user_id"]}),
            "cost_micro_eur": sum(r["cost_micro_eur"] for r in rows),
            "tokens_in": sum(r["tokens_in"] or 0 for r in rows),
            "tokens_out": sum(r["tokens_out"] or 0 for r in rows),
            "p50_ms": _ms(percentile_cont(timed, 0.5)),
            "p95_ms": _ms(percentile_cont(timed, 0.95)),
            "by_surface": {}, "by_status": {},
        }
        days: dict = {}
        models: dict = {}
        for r in rows:
            totals["by_surface"][r["surface"]] = totals["by_surface"].get(r["surface"], 0) + 1
            totals["by_status"][r["status"]] = totals["by_status"].get(r["status"], 0) + 1
            day = days.setdefault(r["created_at"].astimezone(timezone.utc).date(),
                                  {"interactions": 0, "chat": 0, "ask": 0, "ask_revision": 0,
                                   "visitor": 0, "user": 0, "errors": 0, "cost_micro_eur": 0})
            day["interactions"] += 1
            day[r["surface"]] += 1
            day[r["asker"]] += 1
            day["errors"] += r["status"] == "error"
            day["cost_micro_eur"] += r["cost_micro_eur"]
            if r["model"] is not None:
                models.setdefault(r["model"], []).append(r)
        by_model = sorted(
            ({"model": m, "interactions": len(rs),
              "cost_micro_eur": sum(r["cost_micro_eur"] for r in rs),
              "p50_ms": _ms(percentile_cont(
                  [r["duration_ms"] for r in rs
                   if r["status"] in MODEL_RAN and r["duration_ms"] is not None], 0.5))}
             for m, rs in models.items()),
            key=lambda m: (-m["interactions"], m["model"]))
        return {"totals": totals,
                "by_day": fill_days([{"day": d, **c} for d, c in days.items()], since,
                                    datetime.now(timezone.utc)),
                "by_model": by_model}
