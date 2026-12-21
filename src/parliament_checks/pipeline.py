"""Reading and checking the Parliament's speeches, a day at a time, newest first.

For each sitting day from the most recent back (owner, 2026-12-17: "start from
the most recent day and go back in time"):

1. every speech of the day not read yet goes through the claims step, with
   its English when it was made in another language, so each claim is quoted
   in both; a speech with no claims is recorded too, and is not read again;
2. every claim of the day within Dargle's data is checked, a few side by side.

A report comes out without the English of what was said in other languages;
that follows hours later (3 to 6 in December 2026). As a speech is read once,
one still without its English is left for a later run, for a week at most
(TRANSLATION_WAIT).

A run can stop anywhere: a speech whose claims step failed is read next time,
and a check a killed run left half-done goes back to waiting when the next run
starts; a failed check waits again when a run is asked to (`retry_failed`).
`max_checks` bounds what one run spends, and its `Pacer` how fast it asks the
model provider, whose limit the site's users share (pacing.py). A run stops
when `stop_after` checks in a row have failed: the provider is down, or the
account's credit is spent.

Every claims step and every check is written to the audit log with what it ran
with (audit.py, owner 2026-12-18). With `recheck`, a run also checks again the
claims whose verdict came from another setup (another model, provider or
prompt), newest day first; such a claim shows its earlier verdict until the new
one replaces it, and keeps it if the new check fails. `recheck_setup` narrows
that to the claims of one setup ("": the checks made before the audit log).
"""
from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Protocol

from loguru import logger

from src.ask.claims import ClaimsUnavailable, ListedClaim
from src.infra.postgres.models import ParliamentClaimModel, ParliamentSpeechModel
from src.parliament_checks.audit import Setup
from src.parliament_checks.context import context_of, locate
from src.parliament_checks.pacing import CHECK_REQUESTS, Pacer
from src.parliament_checks.source import Speech
from src.parliament_checks.store import ParliamentChecks, Waiting

#: Claims marked waiting per batch of a day: what one round of checks takes.
BATCH = 50

#: How long after the sitting a speech waits for its English; then it is read without.
TRANSLATION_WAIT = timedelta(days=7)


class Extractor(Protocol):
    async def extract(self, text: str, said_on: str = "", source: str = "",
                      translation: str = "") -> list[ListedClaim]: ...

    async def audit_setup(self, translated: bool) -> Setup:
        """What a claims step runs with: its model and the prompt it sends."""


class Source(Protocol):
    async def debates(self, since: date, until: date) -> dict[str, list[str]]: ...

    async def speeches(self, debate_id: str) -> list[Speech]: ...

    def title(self, debate_id: str) -> str: ...


@dataclass(frozen=True)
class Outcome:  # pylint: disable=too-many-instance-attributes
    """What one check found: its verdict and the answer page that explains it,
    or why it failed (status "failed")."""

    status: str
    verdict: str | None = None
    summary: str = ""
    answer_id: str | None = None
    published: bool = False
    error: str = ""
    #: For the audit log: the message the model was given, and every record
    #: of the claim the check made ({args, result}), refused ones included.
    request: str = ""
    records: tuple = ()


class Checker(Protocol):
    async def check(self, claim: ParliamentClaimModel,
                    speech: ParliamentSpeechModel) -> Outcome: ...


@dataclass
class Report:  # pylint: disable=too-many-instance-attributes
    """What a run did, for its log."""

    days: list[str] = field(default_factory=list)
    speeches_read: int = 0
    speeches_failed: int = 0
    #: Left for a later run: their English is not out yet.
    speeches_waiting: int = 0
    claims_listed: int = 0
    out_of_scope: int = 0
    #: Quotes found in neither the speech nor its English: the page cannot mark them.
    quotes_unplaced: int = 0
    checked: int = 0
    #: Of those checked, the claims checked before with another setup.
    rechecked: int = 0
    failed: int = 0
    verdicts: Counter = field(default_factory=Counter)

    def line(self) -> str:
        return (f"days {', '.join(self.days) or '-'}; speeches read {self.speeches_read} "
                f"({self.speeches_failed} failed, {self.speeches_waiting} waiting for their "
                f"English); claims {self.claims_listed} "
                f"({self.out_of_scope} out of scope, {self.quotes_unplaced} unplaced); "
                f"checked {self.checked} ({self.rechecked} again), failed {self.failed}; "
                f"verdicts {dict(sorted(self.verdicts.items()))}")


def placed(quote: str, text: str) -> bool:
    """Whether a page can find the quote in the text."""
    return locate(text, quote) is not None


class Pipeline:  # pylint: disable=too-few-public-methods,too-many-instance-attributes
    """One run over a range of sitting days."""

    # The run's parts and its limits.
    # pylint: disable-next=too-many-arguments
    def __init__(self, source: Source, extractor: Extractor, store: ParliamentChecks,
                 checker: Checker | None, *, concurrency: int = 2,
                 max_checks: int | None = None, pacer: Pacer | None = None,
                 retry_failed: bool = False, setup: Setup | None = None,
                 recheck: bool = False, recheck_setup: str | None = None,
                 stop_after: int = 10, today: date | None = None) -> None:
        self._source = source
        self._extractor = extractor
        self._store = store
        #: None: list the claims only, check none.
        self._checker = checker
        self._concurrency = max(1, concurrency)
        self._left = max_checks
        self._pacer = pacer or Pacer(0)
        self._retry_failed = retry_failed
        #: What the checks run with (checker.py `check_setup`), for the audit log.
        self._setup = setup
        self._recheck = setup.key if recheck and setup is not None else ""
        #: Check again only the claims checked with this setup ("": before the audit log).
        self._recheck_setup = recheck_setup
        self._stop_after = max(1, stop_after)
        self._failed_in_row = 0
        self._today = today or datetime.now(timezone.utc).date()
        self.report = Report()

    async def run(self, since: date, until: date) -> Report:
        released = await self._store.release_interrupted()
        if self._retry_failed:
            released += await self._store.requeue_failed()
        if self._setup is not None:
            await self._store.keep_prompts(self._setup.texts)
        await self._store.commit()
        if released:
            logger.info("parliament checks: {} checks are waiting again", released)
        days = await self._source.debates(since, until)
        for day, debate_ids in days.items():
            self.report.days.append(day)
            logger.info("parliament checks: {} ({} debates)", day, len(debate_ids))
            for debate_id in debate_ids:
                await self._read(debate_id)
            if self._checker is not None:
                await self._check_day(date.fromisoformat(day))
            if self._left == 0:
                logger.info("parliament checks: the run's checks are spent or failing; "
                            "stopping at {}", day)
                break
        return self.report

    async def refresh_context(self, since: date, until: date) -> int:
        """Give the claims listed before checks were blind (migration 049) the
        passage they stand in and their debate's subject, from the speeches as
        fontem-api serves them now; nothing is listed or checked. The number
        of claims given a passage."""
        given = 0
        for debate_ids in (await self._source.debates(since, until)).values():
            for debate_id in debate_ids:
                given += await self._refresh_debate(debate_id)
        return given

    async def _refresh_debate(self, debate_id: str) -> int:
        """One debate's claims given their passage, and its speeches its title."""
        speeches = {s.speech_id: s for s in await self._source.speeches(debate_id)}
        given = 0
        for claim in await self._store.claims_of(list(speeches)):
            speech = speeches[claim.speech_id]
            context = "" if claim.context else context_of(
                speech.text, speech.text_en, claim.quote, claim.quote_en, speech.speaker_names)
            if context:
                await self._store.set_context(claim.id, context)
                given += 1
        for speech_id in await self._store.read_speeches(list(speeches)):
            await self._store.set_title(speech_id, self._source.title(debate_id))
        await self._store.commit()
        return given

    # ── step one: the claims in each speech ──────────────────────

    async def _read(self, debate_id: str) -> None:
        speeches = [s for s in await self._source.speeches(debate_id) if s.text.strip()]
        done = await self._store.read_speeches([s.speech_id for s in speeches])
        unread = [s for s in speeches if s.speech_id not in done]
        todo = [s for s in unread if not self._left_for_later(s)]
        self.report.speeches_waiting += len(unread) - len(todo)
        if not todo:
            return
        gate = asyncio.Semaphore(self._concurrency)

        async def listed(speech: Speech) -> tuple[Speech, list[ListedClaim] | None]:
            async with gate:
                await self._pacer.take(1)
                translation = speech.text_en if speech.text_en.strip() else ""
                try:
                    return speech, await self._extractor.extract(
                        speech.text, speech.date, speech.report_url, translation)
                except ClaimsUnavailable as exc:
                    logger.warning("parliament checks: claims of {} not listed: {}",
                                   speech.speech_id, exc)
                    return speech, None

        for speech, claims in await asyncio.gather(*(listed(s) for s in todo)):
            await self._log_claims(speech, claims)
            if claims is None:
                self.report.speeches_failed += 1
                continue
            await self._store.add_speech(*self._rows(speech, claims))
            self.report.speeches_read += 1
        await self._store.commit()

    def _left_for_later(self, speech: Speech) -> bool:
        return (speech.awaits_english
                and self._today - date.fromisoformat(speech.date) < TRANSLATION_WAIT)

    async def _log_claims(self, speech: Speech, claims: list[ListedClaim] | None) -> None:
        """A claims step, in the audit log: its model, its prompt, its list."""
        setup = await self._extractor.audit_setup(bool(speech.text_en.strip()))
        await self._store.keep_prompts(setup.texts)
        await self._store.log({
            "step": "claims", "speech_id": speech.speech_id, **setup.row(),
            "status": "failed" if claims is None else "listed",
            "error": "the claims step failed" if claims is None else "",
            "result": [c.as_dict() for c in claims or []]})

    def _rows(self, speech: Speech, claims: list[ListedClaim],
              ) -> tuple[ParliamentSpeechModel, list[ParliamentClaimModel]]:
        day = date.fromisoformat(speech.date)
        row = ParliamentSpeechModel(
            speech_id=speech.speech_id, debate_id=speech.debate_id, sitting_date=day,
            person_id=speech.person_id, language=speech.language,
            report_url=speech.report_url, debate_title=self._source.title(speech.debate_id),
            claims=len(claims))
        english = speech.text_en or speech.text
        out = []
        for position, claim in enumerate(claims):
            quote_en = claim.quote_en or (claim.quote if not speech.text_en else "")
            if not (placed(claim.quote, speech.text) or placed(quote_en, english)):
                self.report.quotes_unplaced += 1
            self.report.claims_listed += 1
            if not claim.in_scope:
                self.report.out_of_scope += 1
            out.append(ParliamentClaimModel(
                speech_id=speech.speech_id, debate_id=speech.debate_id, sitting_date=day,
                person_id=speech.person_id, position=position, quote=claim.quote,
                quote_en=quote_en, context=context_of(speech.text, speech.text_en, claim.quote,
                                                      quote_en, speech.speaker_names),
                claim=claim.claim, question=claim.question,
                in_scope=claim.in_scope, status="listed" if claim.in_scope else "out_of_scope",
                verdict=None, summary="", answer_id=None, published=False, error=""))
        return row, out

    # ── step two: each claim, checked ────────────────────────────

    async def _check_day(self, day: date) -> None:
        taken: set[str] = set()
        while self._left != 0:
            take = BATCH if self._left is None else min(BATCH, self._left)
            batch = await self._store.waiting(day, take, recheck=self._recheck,
                                              recheck_setup=self._recheck_setup,
                                              skip=frozenset(taken))
            if not batch:
                return
            taken.update(claim.id for claim, _ in batch)
            # A claim checked before keeps showing its verdict while it is checked again.
            again = {claim.id for claim, _ in batch if claim.status == "checked"}
            await self._store.start([claim.id for claim, _ in batch if claim.id not in again])
            await self._store.commit()
            if self._left is not None:
                self._left -= len(batch)
            await self._check_batch(batch, again)

    async def _check_batch(self, batch: list[Waiting], again: set[str]) -> None:
        gate = asyncio.Semaphore(self._concurrency)

        async def checked(claim: ParliamentClaimModel,
                          speech: ParliamentSpeechModel) -> tuple[ParliamentClaimModel, Outcome]:
            async with gate:
                await self._pacer.take(CHECK_REQUESTS)
                try:
                    return claim, await self._checker.check(claim, speech)
                # One check failing must not stop the others: it is kept as failed.
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    return claim, Outcome(status="failed",
                                          error=f"{type(exc).__name__}: {exc}")

        for task in asyncio.as_completed([checked(c, s) for c, s in batch]):
            claim, outcome = await task
            await self._log_check(claim, outcome)
            if outcome.status == "checked" or claim.id not in again:
                # A check that fails again keeps the claim's earlier verdict.
                await self._store.finish(
                    claim.id, status=outcome.status, verdict=outcome.verdict,
                    summary=outcome.summary, answer_id=outcome.answer_id,
                    published=outcome.published, error=outcome.error,
                    checked_with=self._setup.key if self._setup is not None else "")
            await self._store.commit()
            self._count(claim, outcome, again)


    async def _log_check(self, claim: ParliamentClaimModel, outcome: Outcome) -> None:
        """A check, in the audit log: what ran, what it was given, what it found."""
        what = self._setup.row() if self._setup is not None else {}
        await self._store.log({
            "step": "check", "speech_id": claim.speech_id, "claim_id": claim.id, **what,
            "status": outcome.status, "verdict": outcome.verdict, "summary": outcome.summary,
            "answer_id": outcome.answer_id, "error": outcome.error[:2000],
            "request": outcome.request, "result": list(outcome.records)})

    def _count(self, claim: ParliamentClaimModel, outcome: Outcome, again: set[str]) -> None:
        """The report, and the stop when checks keep failing."""
        if outcome.status == "checked":
            self.report.checked += 1
            self.report.rechecked += claim.id in again
            self.report.verdicts[outcome.verdict] += 1
            self._failed_in_row = 0
        else:
            self.report.failed += 1
            self._failed_in_row += 1
            logger.warning("parliament checks: claim {} failed: {}", claim.id, outcome.error)
            if self._failed_in_row >= self._stop_after and self._left != 0:
                logger.error("parliament checks: {} checks in a row failed; stopping the run "
                             "(last: {})", self._failed_in_row, outcome.error)
                self._left = 0
        done = self.report.checked + self.report.failed
        if done % 10 == 0:
            logger.info("parliament checks: {} checked, {} failed", self.report.checked,
                        self.report.failed)
