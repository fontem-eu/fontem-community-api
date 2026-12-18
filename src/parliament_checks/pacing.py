"""How fast the checks may ask the model provider.

The provider limits requests per minute for the whole account (Verda answers
429 "rate limit exceeded: tenant rpm"), and the same account serves the
assistant, the search bar and moderation, so the checks must leave room for
the people using the site: on 2026-12-17 four claims steps at once already
drew 429s at night. A run spaces its requests evenly at `rpm` a minute; a
check, an agent turn of several requests, takes `CHECK_REQUESTS` of them.
"""
from __future__ import annotations

import asyncio
import time

#: A fact check's requests to the model: 11 tool calls on average over 60
#: checks with one claim, one verdict (parliament-claims/iterate-2026-12-17;
#: 6.5 before, 2026-12-16), the answer, and two reviews for the one in five
#: that is green or red (src/ask/review.py), rounded up.
CHECK_REQUESTS = 12


class Pacer:  # pylint: disable=too-few-public-methods
    """At most `rpm` requests a minute, spread evenly: each `take(n)` waits
    until n requests' share of the minute has passed since the last."""

    def __init__(self, rpm: float, clock=time.monotonic, sleep=asyncio.sleep) -> None:
        self._gap = 60.0 / rpm if rpm > 0 else 0.0
        self._clock = clock
        self._sleep = sleep
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def take(self, n: int = 1) -> None:
        """Wait for the turn of n requests."""
        if not self._gap:
            return
        async with self._lock:
            now = self._clock()
            start = max(now, self._next)
            self._next = start + n * self._gap
        if start > now:
            await self._sleep(start - now)
