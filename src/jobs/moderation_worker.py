"""The moderation worker: reads every new discussion post with the local model.

A Deployment of its own (deployment/templates/moderation-worker.yaml), one
replica, one post at a time. The model shares a GPU with the assistant, and
the assistant is what people are waiting on in real time; a post can wait
a few seconds more. Two workers would be safe — a post is claimed with
FOR UPDATE SKIP LOCKED and a lease — but would take both of the GPU's slots.

The queue is the discussion_posts table itself (status 'pending'), polled
every POLL_SECONDS while idle. No message broker: the post is already in
Postgres, and a separate queue would be one more thing to keep in step
with it.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys

from loguru import logger

from src.api.di import make_container
from src.repositories.discussion_repository import DiscussionRepository
from src.services.discussion_moderation import ModerationClassifier
from src.services.discussion_service import DiscussionService
from src.services.moderation_worker import run_once

POLL_SECONDS = 2.0
#: After an unexpected error (the database restarting, say), wait this long
#: before trying again rather than spinning on it.
ERROR_PAUSE_SECONDS = 10.0


async def _sleep(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def _main() -> int:
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        logger.error("DATABASE_URL is not set — refusing to guess which database to read")
        return 2
    classifier = ModerationClassifier.from_env()
    logger.info("moderating with {} at {}", classifier.model, classifier.base_url)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    container = make_container(database_url)
    try:
        while not stop.is_set():
            try:
                async with container() as request_container:
                    repo = await request_container.get(DiscussionRepository)
                    service = await request_container.get(DiscussionService)
                    worked = await run_once(repo, service, classifier)
            except Exception:  # pylint: disable=broad-exception-caught
                # Anything else (the database restarting, a bug) is logged and
                # retried; the claimed post's lease runs out and it is taken
                # again, so nothing is lost by carrying on.
                logger.exception("moderation step failed")
                await _sleep(stop, ERROR_PAUSE_SECONDS)
                continue
            if not worked:
                await _sleep(stop, POLL_SECONDS)
    finally:
        await container.close()
    logger.info("moderation worker stopped")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
