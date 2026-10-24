"""The live change log, "unseen", the hub, and the stream's frames."""
from __future__ import annotations

# pylint: disable=missing-function-docstring

import asyncio
import json

import pytest

from src.api.routers.live import frames
from src.infra.memory.mem_live_repo import InMemoryLiveRepository
from src.infra.memory.mem_live_source import MemoryLiveSource
from src.services import audit_context
from src.services.audit_context import AGENT, AuditContext
from src.services.live_hub import LiveHub
from src.services.live_service import LiveService


def _live():
    repo = InMemoryLiveRepository()
    return repo, LiveService(repo)


# pylint: disable-next=too-many-arguments
async def _publish(svc, entity_id="q1", *, by="you", audience=("me", "you"),
                   entity_type="data_query", action="updated", topic="p1"):
    return await svc.publish("data_project", topic, entity_type, entity_id, action,
                             audience=list(audience), actor_id=by)


def _data(frame: str) -> dict:
    line = next(ln for ln in frame.splitlines() if ln.startswith("data: "))
    return json.loads(line[len("data: "):])


# ── the log ──────────────────────────────────────────────────


async def test_an_event_carries_who_from_which_tab_and_who_may_hear():
    _repo, svc = _live()
    token = audit_context.set_current(AuditContext(actor_id="you", client_id="tab-1"))
    try:
        event = await svc.publish("data_project", "p1", "data_query", "q1", "updated",
                                  audience=["you", "me", "", "me"])
    finally:
        audit_context.reset(token)
    assert (event.seq, event.actor_id, event.actor_kind, event.client_id) == (1, "you", "user", "tab-1")
    assert event.audience == ["me", "you"]
    # The audience is the server's business, not the browser's.
    assert "audience" not in event.wire()


async def test_a_change_nobody_may_see_is_not_logged():
    repo, svc = _live()
    assert await _publish(svc, audience=()) is None
    assert repo.all_events() == []


async def test_a_failed_write_does_not_fail_the_change_it_describes():
    class Broken(InMemoryLiveRepository):
        async def append(self, event):
            raise RuntimeError("no table yet")
    assert await _publish(LiveService(Broken())) is None


# ── unseen ───────────────────────────────────────────────────


async def test_unseen_is_what_someone_else_changed_since_you_looked():
    _repo, svc = _live()
    await _publish(svc, "q1", by="you")
    await _publish(svc, "q2", by="me")  # your own hands: seen
    assert [c.entity_id for c in await svc.unseen("me", ["data_project"])] == ["q1"]

    await svc.mark_seen("me", [("data_query", "q1")])
    assert await svc.unseen("me", ["data_project"]) == []

    await _publish(svc, "q1", by="you")
    assert [c.entity_id for c in await svc.unseen("me", ["data_project"])] == ["q1"]


async def test_the_assistant_acting_for_you_is_somebody_else():
    _repo, svc = _live()
    token = audit_context.set_current(AuditContext(actor_id="me", actor_kind=AGENT))
    try:
        await _publish(svc, "q1", by="me")
    finally:
        audit_context.reset(token)
    [change] = await svc.unseen("me", ["data_project"])
    assert (change.entity_id, change.actor_kind) == ("q1", "agent")


async def test_only_the_audience_is_told():
    _repo, svc = _live()
    await _publish(svc, "q1")
    assert await svc.unseen("stranger", ["data_project"]) == []
    assert await svc.unseen("me", ["story"]) == []


async def test_a_deleted_project_takes_its_queries_marks_with_it():
    _repo, svc = _live()
    await _publish(svc, "q1")
    await _publish(svc, "p1", entity_type="data_project", action="deleted")
    assert await svc.unseen("me", ["data_project"]) == []


async def test_notifications_are_streamed_but_not_tracked_as_unseen():
    _repo, svc = _live()
    await svc.publish("discussion", "d1", "notification", "post-1", "created", audience=["me"])
    assert await svc.unseen("me", ["discussion"]) == []


async def test_forgetting_a_user_erases_them_from_the_log():
    repo, svc = _live()
    await _publish(svc, "q1", by="you")
    await _publish(svc, "q2", by="me")
    await svc.forget_user("you")
    events = repo.all_events()
    assert [e.entity_id for e in events] == ["q2"]
    assert all("you" not in e.audience for e in events)
    assert all(c.actor_id != "you" for c in await repo.changes_for("me", ["data_project"], 10))


# ── the hub ──────────────────────────────────────────────────


async def test_the_hub_hands_each_event_to_its_audience_only():
    repo, svc = _live()
    hub = LiveHub(MemoryLiveSource(repo), poll_s=0.05)
    mine, theirs = await hub.subscribe("me"), await hub.subscribe("stranger")
    try:
        await _publish(svc, "q1")
        event = await asyncio.wait_for(mine.queue.get(), 2)
        assert event.entity_id == "q1"
        assert theirs.queue.empty()
        assert hub.cursor == event.seq
    finally:
        await hub.close()


async def test_a_reconnect_is_replayed_what_it_missed_or_told_to_reload():
    repo, svc = _live()
    await _publish(svc, "q1")
    await _publish(svc, "q2", audience=("you",))
    await _publish(svc, "q3")
    hub = LiveHub(MemoryLiveSource(repo), poll_s=0.05)
    await hub.subscribe("me")
    try:
        assert [e.entity_id for e in await hub.replay("me", 0)] == ["q1", "q3"]
        assert [e.entity_id for e in await hub.replay("me", 2)] == ["q3"]
        # A cursor from some other database: ahead of anything here.
        assert await hub.replay("me", 99) is None
        # Pruned past where it left off.
        repo._events = repo._events[2:]  # pylint: disable=protected-access
        assert await hub.replay("me", 0) is None
    finally:
        await hub.close()


async def test_a_stream_that_falls_behind_is_marked_to_reload():
    repo, svc = _live()
    hub = LiveHub(MemoryLiveSource(repo), poll_s=0.05)
    sub = await hub.subscribe("me")
    try:
        for _ in range(sub.queue.maxsize):
            sub.queue.put_nowait(object())
        await _publish(svc, "q1")
        for _ in range(100):
            if sub.overflowed:
                break
            await asyncio.sleep(0.02)
        assert sub.overflowed
    finally:
        await hub.close()


# ── frames ───────────────────────────────────────────────────


async def test_a_fresh_stream_says_hello_pings_streams_and_ends_with_its_token():
    repo, svc = _live()
    await _publish(svc, "q0")
    hub = LiveHub(MemoryLiveSource(repo), poll_s=0.05)
    now = [1000.0]
    gen = frames(hub, "me", None, expires_at=1060.0, clock=lambda: now[0], heartbeat_s=0.05)
    try:
        assert (await anext(gen)).startswith("retry: ")
        hello = await anext(gen)
        assert hello.startswith("id: 1\nevent: hello\n") and _data(hello) == {"seq": 1}
        assert await anext(gen) == ": ping\n\n"

        await _publish(svc, "q1")
        change = await anext(gen)
        assert change.startswith("id: 2\nevent: change\n")
        assert _data(change)["entity_id"] == "q1"

        now[0] = 1061.0
        assert (await anext(gen)).startswith("event: expired\n")
        with pytest.raises(StopAsyncIteration):
            await anext(gen)
        assert hub.streams == 0
    finally:
        await gen.aclose()
        await hub.close()


async def test_a_resumed_stream_replays_then_carries_on():
    repo, svc = _live()
    await _publish(svc, "q1")
    await _publish(svc, "q2")
    hub = LiveHub(MemoryLiveSource(repo), poll_s=0.05)
    gen = frames(hub, "me", 1, expires_at=10**12, heartbeat_s=5)
    try:
        await anext(gen)  # retry
        assert _data(await anext(gen))["entity_id"] == "q2"
        await _publish(svc, "q3")
        assert _data(await anext(gen))["entity_id"] == "q3"
    finally:
        await gen.aclose()
        await hub.close()


async def test_a_stream_that_cannot_be_replayed_is_told_to_reset():
    repo, svc = _live()
    await _publish(svc, "q1")
    hub = LiveHub(MemoryLiveSource(repo), poll_s=0.05)
    gen = frames(hub, "me", 50, expires_at=10**12, heartbeat_s=5)
    try:
        await anext(gen)  # retry
        reset = await anext(gen)
        assert reset.startswith("id: 1\nevent: reset\n")
    finally:
        await gen.aclose()
        await hub.close()
