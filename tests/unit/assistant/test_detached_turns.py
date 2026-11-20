"""A signed-in turn runs on its own and outlives whoever is watching it.

Reported 2026-11-20: on a phone, switching to another app dropped the
connection, the server cancelled the turn, and nothing of it was kept. These
tests hold the runner to the contract the panel now relies on: a turn runs to
its end with nobody following it, its events are numbered and can be read
again from any point, it can be stopped, and a turn that loses its pod ends as
interrupted rather than running forever.
"""
# pylint: disable=missing-function-docstring,protected-access,too-few-public-methods
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone

import pytest

from src.assistant.service import ChatRequest
from src.assistant.tool_runtime import _sse
from src.assistant.turns import (
    DONE,
    INTERRUPTED,
    KEEPALIVE,
    LOST,
    RESTARTED,
    STOPPED,
    InMemoryTurnStore,
    Timing,
    TurnInProgress,
    TurnRunner,
)

FAST = Timing(flush_seconds=0.01, heartbeat_seconds=0.05, stale_seconds=5.0,
              poll_seconds=0.01, keepalive_seconds=0.2, max_seconds=5.0)


def _req(key: str = "chat:a", user: str = "user-1") -> ChatRequest:
    return ChatRequest(user_id=user, conversation_key=key, message="hi", context_block="")


class _Turn:
    """A turn that streams its lines, holding at `hold_at` until released."""

    def __init__(self, lines: list[str], hold_at: int | None = None,
                 fail: bool = False) -> None:
        self.lines = lines
        self.hold_at = hold_at
        self.fail = fail
        self.release = asyncio.Event()
        self.cancelled = False
        self.finished = False

    async def turn(self, _req):
        try:
            for i, line in enumerate(self.lines):
                if i == self.hold_at:
                    await self.release.wait()
                yield line
            if self.fail:
                raise RuntimeError("the turn broke")
            self.finished = True
        except asyncio.CancelledError:
            self.cancelled = True
            raise


def _runner(turn: _Turn, store=None, timing: Timing = FAST) -> TurnRunner:
    @contextlib.asynccontextmanager
    async def open_service():
        yield turn

    return TurnRunner(store or InMemoryTurnStore(), open_service, timing)


def _chunks(n: int) -> list[str]:
    return [_sse("chunk", {"text": f"part {i}"}) for i in range(1, n + 1)]


async def _until(predicate, seconds: float = 3.0) -> None:
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(0.005)


async def _ended(runner: TurnRunner, turn_id: str) -> None:
    async def check():
        record = await runner.store.get(turn_id)
        return record is not None and not record.running
    async with asyncio.timeout(3):
        while not await check():
            await asyncio.sleep(0.005)


async def _read(runner: TurnRunner, turn_id: str, after: int = 0) -> list[str]:
    async with asyncio.timeout(5):
        return [line async for line in runner.follow(turn_id, after)]


def _events(blocks: list[str]) -> list[str]:
    return [b.split("\n", 1)[0].removeprefix("event: ") for b in blocks if b != KEEPALIVE]


class TestNobodyHasToWatch:

    async def test_a_turn_finishes_with_nobody_following_it(self):
        turn = _Turn(_chunks(3))
        runner = _runner(turn)
        record = await runner.start(_req())
        await _ended(runner, record.id)
        assert turn.finished
        assert (await runner.store.get(record.id)).status == DONE
        assert _events(await _read(runner, record.id)) == ["chunk"] * 3 + ["done"]

    async def test_a_follower_that_leaves_does_not_stop_the_turn(self):
        turn = _Turn(_chunks(4), hold_at=2)
        runner = _runner(turn)
        record = await runner.start(_req())
        follower = runner.follow(record.id)
        first = [await anext(follower), await anext(follower)]
        await follower.aclose()  # the phone went to another app
        turn.release.set()
        await _ended(runner, record.id)
        assert turn.finished and not turn.cancelled
        assert [b.rsplit("id: ", 1)[1].strip() for b in first] == ["1", "2"]

    async def test_coming_back_reads_on_from_the_last_event_seen(self):
        turn = _Turn(_chunks(4), hold_at=2)
        runner = _runner(turn)
        record = await runner.start(_req())
        follower = runner.follow(record.id)
        await anext(follower)
        await anext(follower)
        await follower.aclose()
        turn.release.set()
        rest = await _read(runner, record.id, after=2)
        assert '"part 3"' in rest[0] and rest[0].endswith("id: 3\n\n")
        assert _events(rest) == ["chunk", "chunk", "done"]

    async def test_each_event_carries_its_number_after_its_data(self):
        # After, so a reader that looks for `event:` at the start of a block
        # (the e2e suite's) still finds it.
        runner = _runner(_Turn(_chunks(1)))
        record = await runner.start(_req())
        await _ended(runner, record.id)
        first = (await _read(runner, record.id))[0]
        assert first == 'event: chunk\ndata: {"text":"part 1"}\nid: 1\n\n'

    async def test_the_request_that_starts_a_turn_is_told_its_id_first(self):
        runner = _runner(_Turn(_chunks(1)))
        record = await runner.start(_req())
        async with asyncio.timeout(5):
            blocks = [b async for b in runner.follow(record.id, announce=True)]
        assert blocks[0] == _sse("turn", {"turn_id": record.id})

    async def test_a_quiet_turn_keeps_the_connection_alive(self):
        turn = _Turn(_chunks(2), hold_at=1)
        runner = _runner(turn)
        record = await runner.start(_req())
        follower = runner.follow(record.id)
        await anext(follower)
        assert await anext(follower) == KEEPALIVE
        await follower.aclose()
        turn.release.set()
        await _ended(runner, record.id)


class TestOneAtATime:

    async def test_a_second_turn_in_the_same_conversation_is_refused(self):
        turn = _Turn(_chunks(2), hold_at=1)
        runner = _runner(turn)
        first = await runner.start(_req())
        with pytest.raises(TurnInProgress) as refused:
            await runner.start(_req())
        assert refused.value.turn_id == first.id
        turn.release.set()
        await _ended(runner, first.id)

    async def test_other_conversations_and_users_are_not_held_up(self):
        turn = _Turn(_chunks(2), hold_at=1)
        runner = _runner(turn)
        first = await runner.start(_req("chat:a"))
        await runner.start(_req("chat:b"))
        await runner.start(_req("chat:a", user="user-2"))
        turn.release.set()
        await _ended(runner, first.id)


class TestStopping:

    async def test_a_stopped_turn_ends_with_a_stopped_event(self):
        turn = _Turn(_chunks(3), hold_at=1)
        runner = _runner(turn)
        record = await runner.start(_req())
        await _until(lambda: runner.store.events.get(record.id))
        await runner.stop(record.id)
        await _ended(runner, record.id)
        assert turn.cancelled
        assert (await runner.store.get(record.id)).status == STOPPED
        assert _events(await _read(runner, record.id)) == ["chunk", "stopped", "done"]

    async def test_a_turn_on_another_pod_stops_at_its_next_heartbeat(self):
        # Asked through the store only, as a request on another pod would.
        turn = _Turn(_chunks(3), hold_at=1)
        runner = _runner(turn)
        record = await runner.start(_req())
        await runner.store.request_stop(record.id)
        await _ended(runner, record.id)
        assert (await runner.store.get(record.id)).status == STOPPED

    async def test_a_turn_that_runs_too_long_is_stopped_and_says_why(self):
        turn = _Turn(_chunks(2), hold_at=1)
        runner = _runner(turn, timing=Timing(**{**FAST.__dict__, "max_seconds": 0.1}))
        record = await runner.start(_req())
        await _ended(runner, record.id)
        blocks = await _read(runner, record.id)
        assert _events(blocks)[-2:] == ["stopped", "done"]
        assert '"reason":"time"' in blocks[-2]


class TestTurnsThatLoseTheirPod:

    async def test_a_pod_shutting_down_closes_its_turns_as_interrupted(self):
        turn = _Turn(_chunks(2), hold_at=1)
        runner = _runner(turn)
        record = await runner.start(_req())
        await runner.shutdown()
        assert (await runner.store.get(record.id)).status == INTERRUPTED
        blocks = await _read(runner, record.id)
        assert _events(blocks)[-2:] == ["error", "done"]
        assert RESTARTED in blocks[-2]

    async def test_a_follower_closes_a_turn_whose_heartbeat_stopped(self):
        # A turn whose pod died: running in the store, with nothing behind it.
        store = InMemoryTurnStore()
        record = await store.begin("user-1", "chat:a", stale_before=_ago(60),
                                   purge_before=_ago(86400))
        store.turns[record.id] = record.__class__(**{**record.__dict__, "heartbeat_at": _ago(600)})
        runner = _runner(_Turn([]), store)
        blocks = await _read(runner, record.id)
        assert _events(blocks) == ["error", "done"]
        assert LOST in blocks[0]
        assert (await store.get(record.id)).status == INTERRUPTED

    async def test_a_dead_turn_does_not_hold_its_conversation(self):
        store = InMemoryTurnStore()
        dead = await store.begin("user-1", "chat:a", stale_before=_ago(60),
                                 purge_before=_ago(86400))
        store.turns[dead.id] = dead.__class__(**{**dead.__dict__, "heartbeat_at": _ago(600)})
        runner = _runner(_Turn(_chunks(1)), store)
        fresh = await runner.start(_req())
        await _ended(runner, fresh.id)
        assert (await store.get(dead.id)).status == INTERRUPTED


class TestWhatIsKept:

    async def test_a_turn_that_fails_says_so_and_still_ends(self):
        runner = _runner(_Turn(_chunks(1), fail=True))
        record = await runner.start(_req())
        await _ended(runner, record.id)
        assert _events(await _read(runner, record.id)) == ["chunk", "error", "done"]

    async def test_finished_turns_go_after_a_day(self):
        runner = _runner(_Turn(_chunks(1)))
        old = await runner.start(_req("chat:old"))
        await _ended(runner, old.id)
        runner.store.finished_at[old.id] = _ago(2 * 86400)
        fresh = await runner.start(_req("chat:new"))
        assert await runner.store.get(old.id) is None
        await _ended(runner, fresh.id)


def _ago(seconds: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(seconds=seconds)
