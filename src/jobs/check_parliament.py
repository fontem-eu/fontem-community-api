"""Fact-check the European Parliament's speeches (src/parliament_checks).

    python -m src.jobs.check_parliament [--since 2026-12-01] [--until 2026-12-31]
        [--concurrency 2] [--rpm 15] [--max-checks 200] [--claims-only] [--retry-failed]
        [--recheck | --recheck-setup SETUP] [--stop-after 10] [--refresh-context]
        [--lookback-days 60]

The days from `--until` back to `--since`, newest first (default: this month
so far). `--lookback-days` keeps a standing schedule from reading everything
since a fixed `--since` again: it goes back that many days and no further. Only
one run works at a time; another that starts meanwhile leaves at once, as two
would pay for the same checks twice.

A Kubernetes job (templates/parliament-checks-cronjob.yaml) with the API's own
environment: the same database, model provider and services. Settings may also
come from the environment (PARLIAMENT_CHECKS_SINCE, _UNTIL, _LOOKBACK_DAYS,
_CONCURRENCY, _RPM, _MAX_CHECKS, _RECHECK, _RETRY_FAILED), which is how the
CronJob passes them. `--recheck` checks again the claims whose verdict came from
another model, provider or prompt (src/parliament_checks/audit.py);
`--recheck-setup` only those of one setup, by its key in the audit log, or
`none` for the checks made before the audit log. Every step is written to the
audit log either way. `--rpm` is the model requests a minute the run may make:
the provider's limit is the whole account's, the site's users included
(src/parliament_checks/pacing.py).

Exit codes: 0 when the run did its work (a check that failed is kept as failed
and tried again by a later run, if it is reset), 1 when it checked nothing
while every check it tried failed, 2 when it cannot start.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone

import httpx
from loguru import logger
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from src.api.di import make_container
from src.ask.claims import ClaimExtractor
from src.assistant.tool_runtime import _DEFAULT_GMR_API
from src.parliament_checks.checker import AskChecker, check_setup
from src.parliament_checks.pacing import Pacer
from src.parliament_checks.pipeline import Pipeline, Report
from src.parliament_checks.source import SpeechSource
from src.parliament_checks.store import ParliamentChecks


#: How often the claims step asks again after a 429 before the speech waits for the next run.
CLAIMS_RETRIES = 5


def _on(name: str) -> bool:
    return (os.environ.get(name) or "").lower() in {"1", "true"}


def _arguments(argv: list[str] | None = None) -> argparse.Namespace:
    today = datetime.now(timezone.utc).date()
    env = os.environ.get
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--since", type=date.fromisoformat,
                        default=date.fromisoformat(env("PARLIAMENT_CHECKS_SINCE") or
                                                   today.replace(day=1).isoformat()))
    parser.add_argument("--until", type=date.fromisoformat,
                        default=date.fromisoformat(env("PARLIAMENT_CHECKS_UNTIL") or
                                                   today.isoformat()))
    parser.add_argument("--lookback-days", type=int,
                        default=int(env("PARLIAMENT_CHECKS_LOOKBACK_DAYS") or 0),
                        help="go no further back than this many days before --until; "
                             "0 for no limit")
    parser.add_argument("--concurrency", type=int,
                        default=int(env("PARLIAMENT_CHECKS_CONCURRENCY") or 2))
    parser.add_argument("--rpm", type=float,
                        default=float(env("PARLIAMENT_CHECKS_RPM") or 15),
                        help="model requests a minute; 0 for no pacing")
    parser.add_argument("--max-checks", type=int,
                        default=int(env("PARLIAMENT_CHECKS_MAX_CHECKS") or 0),
                        help="the most checks this run makes; 0 for no limit")
    parser.add_argument("--claims-only", action="store_true",
                        help="list the claims, check none")
    parser.add_argument("--retry-failed", action="store_true",
                        default=_on("PARLIAMENT_CHECKS_RETRY_FAILED"),
                        help="check again the claims whose check failed")
    again = parser.add_mutually_exclusive_group()
    again.add_argument("--recheck", action="store_true",
                       default=_on("PARLIAMENT_CHECKS_RECHECK"),
                       help="check again the claims checked with another model, provider "
                            "or prompt")
    again.add_argument("--recheck-setup", type=_setup_key, metavar="SETUP",
                       help="check again only the claims checked with this setup (its key "
                            "in the audit log; none: the checks made before the audit log)")
    parser.add_argument("--stop-after", type=int, default=10,
                        help="stop the run after this many failed checks in a row")
    parser.add_argument("--refresh-context", action="store_true",
                        help="give claims listed before checks were blind their passage and "
                             "debate subject; list and check nothing")
    args = parser.parse_args(argv)
    if args.lookback_days:
        args.since = max(args.since, args.until - timedelta(days=args.lookback_days))
    return args


def _setup_key(value: str) -> str:
    """A setup's key as the claims keep it: none is the checks made before the
    audit log, which name no setup."""
    return "" if value == "none" else value


def exit_code(report: Report) -> int:
    return 1 if report.failed and not report.checked else 0


@asynccontextmanager
async def only_run(database_url: str) -> AsyncIterator[bool]:
    """Whether no other run is working, held until this one ends. A lock on a
    connection of its own: Postgres lets go of it when the run dies."""
    engine = create_async_engine(database_url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as connection:
            yield bool(await connection.scalar(select(func.pg_try_advisory_lock(
                func.hashtextextended("parliament checks", 0)))))
    finally:
        await engine.dispose()


async def _main(args: argparse.Namespace) -> int:
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        logger.error("DATABASE_URL is not set: refusing to guess which database to write")
        return 2
    async with only_run(database_url) as alone:
        if not alone:
            logger.info("parliament checks: another run is working; leaving it to that one")
            return 0
        return await _run(args, database_url)


async def _run(args: argparse.Namespace, database_url: str) -> int:
    container = make_container(database_url)
    api = os.environ.get("GMR_API_INTERNAL", _DEFAULT_GMR_API)
    try:
        async with container() as scope, httpx.AsyncClient(timeout=60.0) as client:
            store = await scope.get(ParliamentChecks)
            setup = check_setup()
            logger.info("parliament checks: checking with {} on {} (setup {})",
                        setup.model, setup.provider, setup.key)
            pipeline = Pipeline(
                SpeechSource(api, client), ClaimExtractor.from_env(retries=CLAIMS_RETRIES), store,
                None if args.claims_only else AskChecker(container),
                concurrency=args.concurrency, max_checks=args.max_checks or None,
                pacer=Pacer(args.rpm), retry_failed=args.retry_failed, setup=setup,
                recheck=args.recheck, recheck_setup=args.recheck_setup,
                stop_after=args.stop_after)
            if args.refresh_context:
                given = await pipeline.refresh_context(args.since, args.until)
                logger.info("parliament checks: {} claims given their passage", given)
                return 0
            report = await pipeline.run(args.since, args.until)
    finally:
        await container.close()
    logger.info("parliament checks: {}", report.line())
    return exit_code(report)


def main() -> None:
    sys.exit(asyncio.run(_main(_arguments())))


if __name__ == "__main__":
    main()
