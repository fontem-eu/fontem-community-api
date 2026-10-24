from __future__ import annotations

import asyncio

from src.domain.live import LiveEvent
from src.infra.memory.mem_live_repo import InMemoryLiveRepository


class MemoryLiveSource:
    """The hub's source over the in-memory log: woken on each append."""

    def __init__(self, repo: InMemoryLiveRepository) -> None:
        self._repo = repo
        self._wake: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    async def start(self) -> None:
        self._wake = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        if self._ring not in self._repo.on_append:
            self._repo.on_append.append(self._ring)

    def _ring(self) -> None:
        # The append may come from another thread's loop (a TestClient call
        # while a stream is open), so hand the wake-up to the hub's own loop.
        if self._loop is not None and self._wake is not None:
            try:
                self._loop.call_soon_threadsafe(self._wake.set)
            except RuntimeError:  # that loop has closed: nobody is listening
                pass

    async def wait(self, timeout: float) -> None:
        assert self._wake is not None
        try:
            await asyncio.wait_for(self._wake.wait(), timeout)
        except asyncio.TimeoutError:
            pass
        self._wake.clear()

    async def since(self, seq: int, limit: int) -> list[LiveEvent]:
        return await self._repo.since(seq, limit)

    async def bounds(self) -> tuple[int, int]:
        return await self._repo.bounds()

    async def housekeeping(self) -> None:
        return None

    async def close(self) -> None:
        if self._ring in self._repo.on_append:
            self._repo.on_append.remove(self._ring)
