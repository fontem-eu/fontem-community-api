"""The Parliament checks' store against Postgres, migrated to head: the audit
log, the prompts it names, and which claims a re-check takes."""
# pylint: disable=redefined-outer-name,missing-function-docstring
from __future__ import annotations

import asyncio
from datetime import date

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.infra.postgres.models import (
    LlmPromptModel, ParliamentClaimModel, ParliamentLogModel, ParliamentSpeechModel,
)
from src.jobs.check_parliament import only_run
from src.parliament_checks.audit import sha256
from src.parliament_checks.store import PgParliamentChecks
from tests.integration.test_migrations_integration import migrated_url  # noqa: F401  pylint: disable=unused-import

DAY = date(2026, 12, 15)


def claim(position: int, status: str, checked_with: str = "") -> ParliamentClaimModel:
    return ParliamentClaimModel(
        speech_id="s1", debate_id="D1", sitting_date=DAY, person_id="1", position=position,
        claim=f"claim {position}", question="q", in_scope=True, status=status,
        verdict="supported" if status == "checked" else None, summary="", published=False,
        error="", checked_with=checked_with)


async def with_store(url: str, scenario):
    """A store over a fresh session with one speech and three claims seeded, the
    scenario run in it, and the tables emptied after."""
    engine = create_async_engine(url.replace("postgresql://", "postgresql+asyncpg://"))
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            store = PgParliamentChecks(session)
            await store.add_speech(
                ParliamentSpeechModel(speech_id="s1", debate_id="D1", sitting_date=DAY,
                                      person_id="1", language="en", report_url="u",
                                      debate_title="t", claims=3),
                [claim(0, "listed"), claim(1, "checked", "old"),
                 claim(2, "checked", "new")])
            await store.commit()
            return await scenario(store)
    finally:
        async with engine.begin() as conn:
            for table in ("parliament_processing_log", "llm_prompts", "parliament_claims",
                          "parliament_checked_speeches"):
                await conn.execute(sa.text(f"DELETE FROM {table}"))
        await engine.dispose()


def positions(rows) -> list[int]:
    return [c.position for c, _ in rows]


def test_a_recheck_takes_the_claims_another_setup_checked(migrated_url):  # noqa: F811
    async def scenario(store):
        plain = await store.waiting(DAY, 10)
        again = await store.waiting(DAY, 10, recheck="new")
        listed = {c.id for c, _ in again if c.position == 0}
        skipped = await store.waiting(DAY, 10, recheck="new", skip=frozenset(listed))
        return positions(plain), positions(again), positions(skipped)
    assert asyncio.run(with_store(migrated_url, scenario)) == ([0], [0, 1], [1])


def test_a_recheck_of_one_setup_takes_only_the_claims_it_checked(migrated_url):  # noqa: F811
    async def scenario(store):
        return [positions(await store.waiting(DAY, 10, recheck_setup=key))
                for key in ("old", "new", "")]
    # "" is the checks made before the audit log: none of the three here.
    assert asyncio.run(with_store(migrated_url, scenario)) == [[0, 1], [0, 2], [0]]


def test_a_finished_check_says_its_setup(migrated_url):  # noqa: F811
    async def scenario(store):
        first = (await store.waiting(DAY, 1))[0][0]
        await store.finish(first.id, status="checked", verdict="not_supported", summary="s",
                           answer_id=None, published=False, checked_with="new")
        await store.commit()
        return positions(await store.waiting(DAY, 10, recheck="new"))
    assert asyncio.run(with_store(migrated_url, scenario)) == [1]


def test_the_audit_log_and_its_prompts_are_kept(migrated_url):  # noqa: F811
    async def scenario(store):
        await store.keep_prompts({"fact_check_system": "Check it."})
        await store.keep_prompts({"fact_check_system": "Check it."})   # kept once
        await store.log({"step": "check", "speech_id": "s1", "claim_id": None,
                         "model": "mistral-5-flash", "provider": "Mistral",
                         "prices": [0.21, 0.025, 0.6],
                         "prompts": {"fact_check_system": sha256("Check it.")},
                         "status": "checked", "verdict": "cant_check", "request": "<<<c>>>",
                         "result": [{"args": {"claims": []}, "result": "{}"}]})
        await store.commit()
        session = store._session  # pylint: disable=protected-access
        prompts = (await session.execute(
            sa.select(LlmPromptModel.sha256, LlmPromptModel.body))).all()
        row = (await session.execute(sa.select(
            ParliamentLogModel.model, ParliamentLogModel.prices,
            ParliamentLogModel.result))).one()
        return prompts, tuple(row)
    prompts, row = asyncio.run(with_store(migrated_url, scenario))
    assert prompts == [(sha256("Check it."), "Check it.")]
    assert row == ("mistral-5-flash", [0.21, 0.025, 0.6], [{"args": {"claims": []}, "result": "{}"}])


def test_only_one_run_works_at_a_time(migrated_url):  # noqa: F811
    url = migrated_url.replace("postgresql://", "postgresql+asyncpg://")

    async def scenario():
        async with only_run(url) as first:
            async with only_run(url) as second:
                pass
        async with only_run(url) as after:
            return first, second, after

    assert asyncio.run(scenario()) == (True, False, True)
