"""What the checks have read and what each claim got, in Postgres.

The pipeline is the only writer, one session at a time: checks run side by
side, but each finished one is written down by the run itself. The pages only
read: a debate's claims, and a speaker's, with their counts.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Protocol

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.infra.postgres.models import (
    LlmPromptModel, ParliamentClaimModel, ParliamentLogModel, ParliamentSpeechModel,
)
from src.parliament_checks.audit import sha256

#: A claim waiting for its check, with the speech it was said in.
Waiting = tuple[ParliamentClaimModel, ParliamentSpeechModel]

#: Claims a page shows: checked, and those outside Dargle's data (never checked).
SHOWN = ("checked", "out_of_scope")


class ParliamentChecks(Protocol):
    """The store the pipeline writes and the pages read."""

    async def read_speeches(self, speech_ids: list[str]) -> set[str]:
        """Which of these speeches the claims step has already read."""

    async def add_speech(self, speech: ParliamentSpeechModel,
                         claims: list[ParliamentClaimModel]) -> None:
        """A speech read, with the claims listed in it."""

    async def release_interrupted(self) -> int:
        """Checks a killed run left `checking` go back to waiting."""

    async def requeue_failed(self) -> int:
        """Failed checks go back to waiting."""

    # The day, how many, and which checked claims count as waiting again.
    # pylint: disable-next=too-many-arguments
    async def waiting(self, day: date, limit: int, *, recheck: str = "",
                      recheck_setup: str | None = None,
                      skip: frozenset[str] = frozenset()) -> list[Waiting]:
        """A day's claims waiting for their check, with their speech (its
        report and its debate's title), in the order they were said. With
        `recheck` (a setup's key), also the claims checked with another setup;
        with `recheck_setup`, also the claims checked with that setup ("": the
        checks made before the audit log); `skip` are claims this run has
        already taken."""

    async def claims_of(self, speech_ids: list[str]) -> list[ParliamentClaimModel]:
        """The claims listed in these speeches."""

    async def set_context(self, claim_id: str, context: str) -> None:
        """The passage a claim stands in, without who said it."""

    async def set_title(self, speech_id: str, title: str) -> None:
        """What a speech's debate was about."""

    async def start(self, claim_ids: list[str]) -> None:
        """These claims are being checked."""

    # One argument per outcome field.
    # pylint: disable-next=too-many-arguments
    async def finish(self, claim_id: str, *, status: str, verdict: str | None, summary: str,
                     answer_id: str | None, published: bool, error: str = "",
                     checked_with: str = "") -> None:
        """A claim's check is over: what it found, or why it failed, and the
        setup it was checked with."""

    async def keep_prompts(self, texts: dict[str, str]) -> None:
        """Prompts (name -> text) the audit log names, kept once each by hash."""

    async def log(self, row: dict) -> None:
        """A row of the audit log (ParliamentLogModel's columns)."""

    async def for_debate(self, debate_id: str) -> list[ParliamentClaimModel]:
        """A debate's claims a page shows, speech by speech."""

    async def for_person(self, person_id: str, limit: int,
                         offset: int) -> list[ParliamentClaimModel]:
        """A speaker's checked claims, the newest first."""

    async def verdicts_of(self, person_id: str) -> dict[str, int]:
        """How many of a speaker's checked claims got each verdict."""

    async def commit(self) -> None: ...


class PgParliamentChecks:
    """ParliamentChecks over the request's session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def read_speeches(self, speech_ids: list[str]) -> set[str]:
        if not speech_ids:
            return set()
        result = await self._session.execute(
            select(ParliamentSpeechModel.speech_id)
            .where(ParliamentSpeechModel.speech_id.in_(speech_ids)))
        return set(result.scalars())

    async def add_speech(self, speech: ParliamentSpeechModel,
                         claims: list[ParliamentClaimModel]) -> None:
        self._session.add(speech)
        await self._session.flush()
        self._session.add_all(claims)

    async def release_interrupted(self) -> int:
        result = await self._session.execute(
            update(ParliamentClaimModel).where(ParliamentClaimModel.status == "checking")
            .values(status="listed"))
        return result.rowcount or 0

    async def requeue_failed(self) -> int:
        result = await self._session.execute(
            update(ParliamentClaimModel).where(ParliamentClaimModel.status == "failed")
            .values(status="listed", error=""))
        return result.rowcount or 0

    # The day, how many, and which checked claims count as waiting again.
    # pylint: disable-next=too-many-arguments
    async def waiting(self, day: date, limit: int, *, recheck: str = "",
                      recheck_setup: str | None = None,
                      skip: frozenset[str] = frozenset()) -> list[Waiting]:
        due = ParliamentClaimModel.status == "listed"
        if recheck:
            due = or_(due, and_(ParliamentClaimModel.status == "checked",
                                ParliamentClaimModel.checked_with != recheck))
        if recheck_setup is not None:
            due = or_(due, and_(ParliamentClaimModel.status == "checked",
                                ParliamentClaimModel.checked_with == recheck_setup))
        query = (
            select(ParliamentClaimModel, ParliamentSpeechModel)
            .join(ParliamentSpeechModel,
                  ParliamentSpeechModel.speech_id == ParliamentClaimModel.speech_id)
            .where(ParliamentClaimModel.sitting_date == day, due))
        if skip:
            query = query.where(ParliamentClaimModel.id.not_in(list(skip)))
        result = await self._session.execute(
            query
            .order_by(ParliamentClaimModel.debate_id.desc(), ParliamentClaimModel.speech_id,
                      ParliamentClaimModel.position)
            .limit(limit))
        return list(result.tuples())

    async def claims_of(self, speech_ids: list[str]) -> list[ParliamentClaimModel]:
        if not speech_ids:
            return []
        result = await self._session.execute(
            select(ParliamentClaimModel).where(ParliamentClaimModel.speech_id.in_(speech_ids)))
        return list(result.scalars())

    async def set_context(self, claim_id: str, context: str) -> None:
        await self._session.execute(
            update(ParliamentClaimModel).where(ParliamentClaimModel.id == claim_id)
            .values(context=context))

    async def set_title(self, speech_id: str, title: str) -> None:
        await self._session.execute(
            update(ParliamentSpeechModel).where(ParliamentSpeechModel.speech_id == speech_id)
            .values(debate_title=title))

    async def start(self, claim_ids: list[str]) -> None:
        if claim_ids:
            await self._session.execute(
                update(ParliamentClaimModel).where(ParliamentClaimModel.id.in_(claim_ids))
                .values(status="checking"))

    # pylint: disable-next=too-many-arguments
    async def finish(self, claim_id: str, *, status: str, verdict: str | None, summary: str,
                     answer_id: str | None, published: bool, error: str = "",
                     checked_with: str = "") -> None:
        await self._session.execute(
            update(ParliamentClaimModel).where(ParliamentClaimModel.id == claim_id)
            .values(status=status, verdict=verdict, summary=summary, answer_id=answer_id,
                    published=published, error=error[:2000], checked_with=checked_with,
                    checked_at=datetime.now(timezone.utc)))

    async def keep_prompts(self, texts: dict[str, str]) -> None:
        for name, body in texts.items():
            await self._session.execute(
                insert(LlmPromptModel).values(sha256=sha256(body), name=name, body=body)
                .on_conflict_do_nothing(index_elements=["sha256"]))

    async def log(self, row: dict) -> None:
        self._session.add(ParliamentLogModel(**row))
        await self._session.flush()

    async def for_debate(self, debate_id: str) -> list[ParliamentClaimModel]:
        result = await self._session.execute(
            select(ParliamentClaimModel)
            .where(ParliamentClaimModel.debate_id == debate_id,
                   ParliamentClaimModel.status.in_(SHOWN))
            .order_by(ParliamentClaimModel.speech_id, ParliamentClaimModel.position))
        return list(result.scalars())

    async def for_person(self, person_id: str, limit: int,
                         offset: int) -> list[ParliamentClaimModel]:
        result = await self._session.execute(
            select(ParliamentClaimModel)
            .where(ParliamentClaimModel.person_id == person_id,
                   ParliamentClaimModel.status == "checked")
            .order_by(ParliamentClaimModel.sitting_date.desc(),
                      ParliamentClaimModel.speech_id.desc(), ParliamentClaimModel.position)
            .limit(limit).offset(offset))
        return list(result.scalars())

    async def verdicts_of(self, person_id: str) -> dict[str, int]:
        result = await self._session.execute(
            select(ParliamentClaimModel.verdict, func.count())  # pylint: disable=not-callable
            .where(ParliamentClaimModel.person_id == person_id,
                   ParliamentClaimModel.status == "checked")
            .group_by(ParliamentClaimModel.verdict))
        return {str(verdict): int(n) for verdict, n in result.all()}

    async def commit(self) -> None:
        await self._session.commit()
