"""The Parliament fact checks' store in memory, for the unit tests.

Mirrors src/parliament_checks/store.py PgParliamentChecks: the same orders and
the same filters, so the tests hold the contract the SQL keeps.
"""
from __future__ import annotations

import uuid
from collections import Counter
from datetime import date, datetime, timezone

from src.infra.postgres.models import ParliamentClaimModel, ParliamentSpeechModel
from src.parliament_checks.audit import sha256
from src.parliament_checks.store import SHOWN, Waiting


class InMemoryParliamentChecks:
    """ParliamentChecks over two dicts."""

    def __init__(self) -> None:
        self.speeches: dict[str, ParliamentSpeechModel] = {}
        self.claims: dict[str, ParliamentClaimModel] = {}
        self.commits = 0
        #: The audit log's rows, and its prompts by hash.
        self.logged: list[dict] = []
        self.prompts: dict[str, tuple[str, str]] = {}

    async def read_speeches(self, speech_ids: list[str]) -> set[str]:
        return {s for s in speech_ids if s in self.speeches}

    async def add_speech(self, speech: ParliamentSpeechModel,
                         claims: list[ParliamentClaimModel]) -> None:
        if speech.speech_id in self.speeches:
            raise ValueError(f"speech {speech.speech_id} already read")
        self.speeches[speech.speech_id] = speech
        for claim in claims:
            claim.id = claim.id or str(uuid.uuid4())
            self.claims[claim.id] = claim

    async def release_interrupted(self) -> int:
        stuck = [c for c in self.claims.values() if c.status == "checking"]
        for claim in stuck:
            claim.status = "listed"
        return len(stuck)

    async def requeue_failed(self) -> int:
        failed = [c for c in self.claims.values() if c.status == "failed"]
        for claim in failed:
            claim.status, claim.error = "listed", ""
        return len(failed)

    # The day, how many, and which checked claims count as waiting again.
    # pylint: disable-next=too-many-arguments
    async def waiting(self, day: date, limit: int, *, recheck: str = "",
                      recheck_setup: str | None = None,
                      skip: frozenset[str] = frozenset()) -> list[Waiting]:
        def due(c: ParliamentClaimModel) -> bool:
            if c.status == "listed":
                return True
            if c.status != "checked":
                return False
            setup = c.checked_with or ""
            return bool(recheck and setup != recheck) or setup == recheck_setup
        rows = sorted((c for c in self.claims.values()
                       if c.sitting_date == day and due(c) and c.id not in skip),
                      key=lambda c: (_desc(c.debate_id), c.speech_id, c.position))
        return [(c, self.speeches[c.speech_id]) for c in rows[:limit]]

    async def claims_of(self, speech_ids: list[str]) -> list[ParliamentClaimModel]:
        return [c for c in self.claims.values() if c.speech_id in set(speech_ids)]

    async def set_context(self, claim_id: str, context: str) -> None:
        self.claims[claim_id].context = context

    async def set_title(self, speech_id: str, title: str) -> None:
        self.speeches[speech_id].debate_title = title

    async def start(self, claim_ids: list[str]) -> None:
        for claim_id in claim_ids:
            self.claims[claim_id].status = "checking"

    # pylint: disable-next=too-many-arguments
    async def finish(self, claim_id: str, *, status: str, verdict: str | None, summary: str,
                     answer_id: str | None, published: bool, error: str = "",
                     checked_with: str = "") -> None:
        claim = self.claims[claim_id]
        claim.status, claim.verdict, claim.summary = status, verdict, summary
        claim.answer_id, claim.published, claim.error = answer_id, published, error[:2000]
        claim.checked_with = checked_with
        claim.checked_at = datetime.now(timezone.utc)

    async def keep_prompts(self, texts: dict[str, str]) -> None:
        for name, body in texts.items():
            self.prompts.setdefault(sha256(body), (name, body))

    async def log(self, row: dict) -> None:
        self.logged.append(dict(row))

    async def for_debate(self, debate_id: str) -> list[ParliamentClaimModel]:
        return sorted((c for c in self.claims.values()
                       if c.debate_id == debate_id and c.status in SHOWN),
                      key=lambda c: (c.speech_id, c.position))

    async def for_person(self, person_id: str, limit: int,
                         offset: int) -> list[ParliamentClaimModel]:
        rows = sorted((c for c in self.claims.values()
                       if c.person_id == person_id and c.status == "checked"),
                      key=lambda c: (_desc(c.sitting_date.isoformat()), _desc(c.speech_id),
                                     c.position))
        return rows[offset:offset + limit]

    async def verdicts_of(self, person_id: str) -> dict[str, int]:
        return dict(Counter(str(c.verdict) for c in self.claims.values()
                            if c.person_id == person_id and c.status == "checked"))

    async def commit(self) -> None:
        self.commits += 1


def _desc(text: str) -> tuple[int, ...]:
    """A sort key that orders strings newest (greatest) first."""
    return tuple(-ord(ch) for ch in text) + (1,)
