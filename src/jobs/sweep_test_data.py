"""Delete what the e2e suite has left behind in a test environment.

Every gate run registers accounts, opens chats, writes stories, builds Studio
projects and starts discussions, and almost none of it is deleted. By
2026-10-29 testing held 2,175 registered test accounts, about 4,000 assistant
conversations, 8,700 stories, 850 dossiers and 370,000 authorization audit
rows, three months of runs, and every list the suite opens walked through
them. Run weekly as a CronJob (deployment/templates/test-data-sweep-cronjob.yaml),
this keeps about a week of that load rather than all of it.

What goes, once older than ``--older-than`` hours (so no run in progress is
touched):

- accounts the suite registers for one run: a name, the run's timestamp or a
  random hex id, ``@example.com`` (EPHEMERAL_EMAIL). They are erased the way
  DELETE /users/me erases a person (src/services/account_erasure);
- the content of the accounts the suite signs in as every run (FIXTURE_ACCOUNTS):
  chats, stories, dossiers, investigations, Studio projects, visualizations,
  discussions and notifications. The accounts themselves stay;
- the logs every run appends to: authorization audit, activity, the mock
  mailbox, expired sign-in sessions and spent one-time tokens. The live event
  log keeps its own 14 days (src/infra/postgres/pg_live_source.py).

Everything else stays, the seeded accounts (briefings, feed catalogue) and any
account that matches neither list included. Discussion photos, and the
avatars and story uploads of erased accounts, also leave object storage.

Runs only in a namespace on ALLOWED_NAMESPACES. Exit codes:
  0  swept, or nothing to sweep
  1  swept, but at least one account or stored photo could not be removed
  2  refused: wrong namespace, no database, or a protected account named
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from loguru import logger
from minio.error import MinioException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from urllib3.exceptions import HTTPError

from src.api.di import make_container
from src.assistant.repository import AssistRepository
from src.infra.minio_client import MinioStorage
from src.services.account_erasure import erase_account
from src.services.live_service import LiveService

#: Where this may run. Production is not on it and never will be.
ALLOWED_NAMESPACES = frozenset({"fontem-testing", "fontem-staging"})

#: The accounts the suite signs in as on every run (TEST_EMAIL and the
#: permission tests' three). Their content goes; the accounts stay.
FIXTURE_ACCOUNTS = (
    "researcher@fontem.eu",
    "permui-contrib@example.com",
    "permui-viewer@example.com",
    "permui-outsider@example.com",
)

#: Seeded once and read by the suite: never swept, never erased.
SEED_ACCOUNTS = (
    "e2e-briefings-fixture@fontem.internal",
    "feed-catalogue-seed@fontem.internal",
)

#: inv-1790000000000@example.com, chatiso-1790000000000-r1@example.com,
#: race-b85d0eb14a@example.com. A POSIX regex, for Postgres's ``~``.
EPHEMERAL_EMAIL = (
    r"^[a-z][a-z0-9]*(-[a-z0-9]+)*-([0-9]{10,}(-r[0-9]+)?|[0-9a-f]{10})@example\.com$"
)

_FIXTURES = "SELECT id FROM users WHERE email = ANY(:fixtures)"
_DOOMED_ACCOUNTS = (
    "SELECT id FROM users WHERE ((email ~ :ephemeral AND created_at < :cutoff)"
    " OR email = ANY(:erase)) AND NOT email = ANY(:protected)"
)
_OWNED_OLD = f"IN ({_FIXTURES}) AND created_at < :cutoff"

# The logs first: they are the largest tables, and the account erasures
# below scan activity_log once per account.
EXHAUST = (
    ("authorization audit entries", "DELETE FROM authz_audit WHERE timestamp < :cutoff"),
    ("activity log entries", "DELETE FROM activity_log WHERE created_at < :cutoff"),
    ("mock mail messages", "DELETE FROM mock_mail_messages WHERE created_at < :cutoff"),
    ("expired sign-in sessions", "DELETE FROM refresh_token_families WHERE expires_at < now()"),
    ("spent one-time tokens",
     "DELETE FROM auth_tokens WHERE expires_at < now() OR consumed_at < :cutoff"),
)

# Photos before anything that cascades to them: the cascade would delete the
# rows without saying which objects they named. A photo goes when its post,
# its post's discussion or a post it replies under goes, or its author does.
_PHOTOS = f"""
WITH RECURSIVE doomed_posts AS (
    SELECT p.id FROM discussion_posts p
    WHERE p.author_id IN ({_DOOMED_ACCOUNTS})
       OR p.author_id {_OWNED_OLD}
       OR p.discussion_id IN (
           SELECT id FROM discussions
           WHERE author_id IN ({_DOOMED_ACCOUNTS}) OR author_id {_OWNED_OLD})
  UNION
    SELECT p.id FROM discussion_posts p JOIN doomed_posts d ON p.reply_to = d.id
)
DELETE FROM discussion_photos
WHERE post_id IN (SELECT id FROM doomed_posts)
   OR author_id IN ({_DOOMED_ACCOUNTS})
   OR author_id {_OWNED_OLD}
RETURNING storage_key
"""

FIXTURE_CONTENT = (
    ("discussions", f"DELETE FROM discussions WHERE author_id {_OWNED_OLD}"),
    ("discussion posts", f"DELETE FROM discussion_posts WHERE author_id {_OWNED_OLD}"),
    # By last use: a chat continued since the cutoff stays. The activity it
    # led to is unlinked, not deleted, as clearing a chat in the app does.
    ("assistant conversations", f"""
        WITH gone AS (
            DELETE FROM assist_conversations
            WHERE user_id IN ({_FIXTURES}) AND updated_at < :cutoff RETURNING id
        ), unlinked AS (
            UPDATE activity_log SET conversation_id = NULL, message_id = NULL
            WHERE conversation_id IN (SELECT id FROM gone) RETURNING 1
        )
        SELECT count(*) FROM gone"""),
    # Sections, branches, revisions, reviews, access and tags cascade.
    ("stories", f"DELETE FROM reports WHERE created_by {_OWNED_OLD}"),
    ("dossiers", f"DELETE FROM dossiers WHERE created_by {_OWNED_OLD}"),
    ("visualizations", f"DELETE FROM visualizations WHERE created_by {_OWNED_OLD}"),
    # Queries and plots cascade; the grants do not (see below).
    ("studio projects", f"DELETE FROM data_projects WHERE created_by {_OWNED_OLD}"),
    # A story names its investigation with no foreign key: a newer one is
    # detached, as deleting an investigation in the app does by default.
    ("investigations", f"""
        WITH gone AS (
            DELETE FROM investigations WHERE created_by {_OWNED_OLD} RETURNING id
        ), detached AS (
            UPDATE reports SET investigation_id = NULL
            WHERE investigation_id IN (SELECT id FROM gone) RETURNING 1
        )
        SELECT count(*) FROM gone"""),
    ("notifications", f"DELETE FROM notifications WHERE user_id {_OWNED_OLD}"),
    # resource_grants names its project by id with no foreign key, and
    # deleting a project in the app leaves its grants behind too.
    ("orphaned project grants", """
        DELETE FROM resource_grants g WHERE g.resource_type = 'data_project'
        AND NOT EXISTS (SELECT 1 FROM data_projects p WHERE p.id = g.resource_id)"""),
)


@dataclass
class SweepReport:
    """What one sweep found and removed."""

    removed: dict[str, int] = field(default_factory=dict)
    #: Accounts that could not be erased, with the reason.
    failed: list[str] = field(default_factory=list)
    #: Object-storage prefixes of what was deleted: photos, and the
    #: avatars and story uploads of the erased accounts.
    stored: list[str] = field(default_factory=list)


def is_ephemeral(email: str) -> bool:
    """Whether ``email`` is one the suite registers for a single run."""
    return re.fullmatch(EPHEMERAL_EMAIL, email) is not None


async def _count(session: AsyncSession, sql: str, params: dict) -> int:
    result = await session.execute(text(sql), params)
    return result.scalar_one() if result.returns_rows else result.rowcount


async def _erase(
    session: AsyncSession, assist: AssistRepository, live: LiveService,
    accounts: list, report: SweepReport,
) -> int:
    """Erase each account; return how many went."""
    erased = 0
    for uid, email in accounts:
        # One savepoint each: an account the erasure cannot remove (a
        # reference it does not know about) is reported, not fatal.
        try:
            async with session.begin_nested():
                stored = await erase_account(session, assist, live, str(uid))
            report.stored += stored
            erased += 1
        except DBAPIError as exc:
            report.failed.append(f"{email}: {exc.orig}")
    return erased


async def sweep(
    session: AsyncSession, assist: AssistRepository, live: LiveService, *,
    cutoff: datetime, erase: tuple[str, ...] = (),
) -> SweepReport:
    """Delete test leftovers older than ``cutoff`` in the session's transaction.

    ``erase`` names further accounts to erase outright, whatever their address
    or age. Nothing is committed here.
    """
    report = SweepReport()
    params = {"cutoff": cutoff, "fixtures": list(FIXTURE_ACCOUNTS),
              "protected": list(FIXTURE_ACCOUNTS + SEED_ACCOUNTS),
              "ephemeral": EPHEMERAL_EMAIL, "erase": list(erase)}
    for label, sql in EXHAUST:
        report.removed[label] = await _count(session, sql, params)

    keys = await session.execute(text(_PHOTOS), params)
    report.stored = [row.storage_key for row in keys]
    report.removed["discussion photos"] = len(report.stored)

    accounts = await session.execute(
        text(f"SELECT id, email FROM users WHERE id IN ({_DOOMED_ACCOUNTS}) ORDER BY created_at"),
        params)
    report.removed["test accounts"] = await _erase(session, assist, live, accounts.all(), report)

    for label, sql in FIXTURE_CONTENT:
        report.removed[label] = await _count(session, sql, params)
    return report


def _remove_stored(prefixes: list[str]) -> list[str]:
    """Delete the stored files; return the prefixes that could not be removed."""
    if not prefixes:
        return []
    try:
        storage = MinioStorage()
    except KeyError as exc:
        logger.error("{} stored files left behind: {} is not set", len(prefixes), exc)
        return prefixes
    left = []
    for prefix in prefixes:
        try:
            storage.delete_prefix(prefix)
        except (MinioException, HTTPError) as exc:
            logger.error("stored files under {} not removed: {}", prefix, exc)
            left.append(prefix)
    return left


async def run(
    database_url: str, *, older_than: timedelta, dry_run: bool = False,
    erase: tuple[str, ...] = (),
) -> int:
    """One sweep against ``database_url``; returns the process exit code."""
    started = time.monotonic()
    cutoff = datetime.now(timezone.utc) - older_than
    container = make_container(database_url)
    try:
        async with container() as request_container:
            session = await request_container.get(AsyncSession)
            report = await sweep(
                session, await request_container.get(AssistRepository),
                await request_container.get(LiveService), cutoff=cutoff, erase=erase)
            if dry_run:
                await session.rollback()
            else:
                await session.commit()
    finally:
        await container.close()

    verb = "would remove" if dry_run else "removed"
    for label, count in report.removed.items():
        logger.info("{} {} {}", verb, count, label)
    for failure in report.failed:
        logger.error("could not erase {}", failure)
    left = [] if dry_run else await asyncio.to_thread(_remove_stored, report.stored)
    logger.info("{} test data older than {:%Y-%m-%d %H:%M} UTC: {} rows in {:.0f} s{}",
                "dry run over" if dry_run else "swept", cutoff, sum(report.removed.values()),
                time.monotonic() - started, "; rolled back" if dry_run else "")
    return 1 if report.failed or left else 0


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m src.jobs.sweep_test_data")
    parser.add_argument("--older-than", type=float, default=24.0, metavar="HOURS",
                        help="keep anything newer than this (default 24)")
    parser.add_argument("--dry-run", action="store_true",
                        help="report what would go, then roll back")
    parser.add_argument("--erase", action="append", default=[], metavar="EMAIL",
                        help="also erase this account outright (repeatable)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Check where this is running, then sweep."""
    args = _parse(sys.argv[1:] if argv is None else argv)
    namespace = os.environ.get("POD_NAMESPACE", "")
    if namespace not in ALLOWED_NAMESPACES:
        logger.error("refusing to sweep in namespace {!r}: only {} hold test data",
                     namespace, ", ".join(sorted(ALLOWED_NAMESPACES)))
        return 2
    protected = sorted(set(args.erase) & set(FIXTURE_ACCOUNTS + SEED_ACCOUNTS))
    if protected:
        logger.error("refusing to erase {}: the suite signs in as it", ", ".join(protected))
        return 2
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        logger.error("DATABASE_URL is not set — refusing to guess which database to sweep")
        return 2
    return asyncio.run(run(database_url, older_than=timedelta(hours=args.older_than),
                           dry_run=args.dry_run, erase=tuple(args.erase)))


if __name__ == "__main__":
    sys.exit(main())
