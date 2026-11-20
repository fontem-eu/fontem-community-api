"""The HTTP side of turns that outlive their request (src/assistant/turns.py).

The chat stream names its turn and numbers its events; a turn can be read
back from any point, stopped, and found from the conversation while it runs;
a second message while one runs is refused; and nobody can see or stop
another user's turn. Starlette's TestClient collects a whole response before
returning it, so a turn held open runs its request on another thread while
the test makes the others.
"""
# pylint: disable=redefined-outer-name,unused-argument,missing-function-docstring
from __future__ import annotations

import asyncio
import threading
import time

import pytest

from src.assistant.context import TurnLimits
from src.assistant.repository import InMemoryAssistRepository
from src.assistant.service import AssistantService
from src.assistant.tool_runtime import _sse
from src.assistant.turns import InMemoryTurnStore
from tests.conftest import make_headers, seed_user


class _HeldProxy:
    """Streams one chunk, holds until released, then another."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.hold = True

    async def stream(self, _payload):
        yield _sse("chunk", {"text": "first"})
        while self.hold and not self.release.is_set():
            await asyncio.sleep(0.01)
        yield _sse("chunk", {"text": " second"})


@pytest.fixture()
def held(services):
    proxy = _HeldProxy()
    services["assistant_service"] = AssistantService(
        repo=InMemoryAssistRepository(), proxy_client=proxy,
        base_system_prompt="Test assistant.", turn_limits=TurnLimits(),
        context_char_budget=8000)
    services["turn_store"] = InMemoryTurnStore()
    for user in ("user-1", "user-2"):
        asyncio.get_event_loop().run_until_complete(seed_user(services["user_repo"], user))
    yield proxy
    proxy.release.set()


def _ask(client, key="chat:a", user="user-1"):
    return client.post("/assist/chat/stream", headers=make_headers(user),
                       json={"message": "hi", "conversation_key": key, "context_block": ""})


def _in_background(client, **kwargs) -> dict:
    """Send a turn on another thread; the dict gets its response when it ends."""
    out: dict = {}
    thread = threading.Thread(target=lambda: out.setdefault("resp", _ask(client, **kwargs)))
    thread.start()
    out["thread"] = thread
    return out


def _running(services, key="chat:a", seconds=3.0):
    store = services["turn_store"]
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        live = [t for t in store.turns.values() if t.running and t.conversation_key == key]
        if live and store.events.get(live[0].id):
            return live[0]
        time.sleep(0.01)
    raise AssertionError("no turn started")


def _blocks(body: str) -> list[str]:
    return [b + "\n\n" for b in body.split("\n\n") if b]


class TestTheStream:

    def test_it_names_its_turn_first_and_numbers_the_rest(self, client, held):
        held.hold = False
        blocks = _blocks(_ask(client).text)
        assert blocks[0].startswith("event: turn\n")
        assert [b.rsplit("id: ", 1)[-1].strip() for b in blocks[1:]] == ["1", "2", "3"]
        assert blocks[-1].startswith("event: done\n")

    def test_a_visitors_turn_still_runs_in_the_request(self, client, held):
        held.hold = False
        body = client.post("/assist/chat/stream", json={
            "message": "hi", "conversation_key": "chat:v", "context_block": ""}).text
        assert "event: turn" not in body and "\nid: " not in body


class TestReadingATurnBack:

    def test_from_the_start_or_from_any_event(self, client, held, services):
        held.hold = False
        _ask(client)
        turn = next(iter(services["turn_store"].turns.values()))
        whole = client.get(f"/assist/turns/{turn.id}/events", headers=make_headers("user-1"))
        rest = client.get(f"/assist/turns/{turn.id}/events?after=2",
                          headers=make_headers("user-1"))
        assert whole.status_code == 200 and "text/event-stream" in whole.headers["content-type"]
        assert len(_blocks(whole.text)) == 3
        assert _blocks(rest.text) == [_sse("done", {}).rstrip("\n") + "\nid: 3\n\n"]

    def test_while_it_runs_and_after_the_first_request_has_gone(self, client, held, services):
        first = _in_background(client)
        turn = _running(services)
        held.release.set()
        body = client.get(f"/assist/turns/{turn.id}/events?after=1",
                          headers=make_headers("user-1")).text
        assert '" second"' in body and "event: done" in body
        first["thread"].join(5)

    def test_someone_elses_turn_is_not_found(self, client, held, services):
        first = _in_background(client)
        turn = _running(services)
        other = make_headers("user-2")
        assert client.get(f"/assist/turns/{turn.id}/events", headers=other).status_code == 404
        assert client.post(f"/assist/turns/{turn.id}/stop", headers=other).status_code == 404
        assert services["turn_store"].turns[turn.id].running
        held.release.set()
        first["thread"].join(5)

    def test_it_needs_an_account(self, client, held):
        assert client.get("/assist/turns/00000000-0000-0000-0000-000000000000/events"
                          ).status_code in (401, 403)


class TestWhileATurnRuns:

    def test_the_conversation_page_names_it(self, client, held, services):
        first = _in_background(client)
        turn = _running(services)
        page = client.get("/assist/conversations/chat:a/messages",
                          headers=make_headers("user-1")).json()
        assert page["active_turn"]["turn_id"] == turn.id
        assert page["active_turn"]["last_seq"] >= 1
        held.release.set()
        first["thread"].join(5)
        page = client.get("/assist/conversations/chat:a/messages",
                          headers=make_headers("user-1")).json()
        assert page["active_turn"] is None

    def test_a_second_message_in_the_same_conversation_is_refused(self, client, held, services):
        first = _in_background(client)
        turn = _running(services)
        resp = _ask(client)
        assert resp.status_code == 409
        assert resp.json()["detail"] == {"reason": "turn_running", "turn_id": turn.id}
        held.release.set()
        first["thread"].join(5)

    def test_it_can_be_stopped(self, client, held, services):
        first = _in_background(client)
        turn = _running(services)
        resp = client.post(f"/assist/turns/{turn.id}/stop", headers=make_headers("user-1"))
        assert resp.status_code == 202 and resp.json()["status"] == "stopping"
        first["thread"].join(5)
        body = first["resp"].text
        assert "event: stopped" in body and body.rstrip().split("\n\n")[-1].startswith(
            "event: done")
        assert services["turn_store"].turns[turn.id].status == "stopped"
        again = client.post(f"/assist/turns/{turn.id}/stop", headers=make_headers("user-1"))
        assert again.json()["status"] == "stopped"
