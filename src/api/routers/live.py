"""Live changes: the stream, and the "unseen" marks.

GET /live is a Server-Sent Events stream of changes the caller may see (see
src/domain/live.py). It is written by hand rather than with the usual route
dependencies, because those resolve the user through a request-scoped
database session that stays checked out for as long as the response runs —
for a stream, as long as the tab is open. A few dozen open tabs would hold
the whole connection pool. So the token is verified here without a
session, the ban check uses a scope of its own that closes before the
first byte is sent, and the stream holds nothing but its queue.

The stream ends when the access token expires (15 minutes): the browser
reconnects with a fresh one and the ``Last-Event-ID`` it last saw, and is
replayed what it missed. A ban or revoked access therefore takes effect
within one token lifetime, and a long-lived stream never outlives the
credential that opened it.

Frames:

* ``hello`` — on a fresh connection; its id is the cursor to resume from;
* ``change`` — one event (LiveEvent.wire());
* ``reset`` — the replay could not be told completely (the browser was away
  too long, or fell too far behind): reload what you show;
* ``expired`` — the token ran out; reconnect with a new one;
* ``: ping`` comments every 20 seconds, so proxies keep the line open.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from src.api.auth import decode_token, get_current_user
from src.api.openapi_responses import AUTH_RESPONSES
from src.domain.live import TRACKED_TYPES, TOPIC_TYPES, LiveEvent
from src.domain.user import User
from src.repositories.user_repository import UserRepository
from src.services.live_hub import LiveHub, Subscription
from src.services.live_service import LiveService

router = APIRouter(prefix="/live", tags=["live"], responses=AUTH_RESPONSES)

#: Under nginx's 300 s proxy_read_timeout, with plenty of room.
HEARTBEAT_S = 20.0
#: How long a browser waits before reconnecting after a dropped line.
RETRY_MS = 5000

_STREAM_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def _frame(event: str, data: dict, seq: int | None = None) -> str:
    head = f"id: {seq}\n" if seq is not None else ""
    return f"{head}event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def _change(e: LiveEvent) -> str:
    return _frame("change", e.wire(), e.seq)


async def _start(hub: LiveHub, user_id: str, last_id: int | None) -> tuple[Subscription, list[str], int]:
    """Subscribe first, then work out what was missed, so nothing that lands
    in between is lost: anything replayed is skipped when it arrives again."""
    sub = await hub.subscribe(user_id)
    if last_id is None:
        return sub, [_frame("hello", {"seq": hub.cursor}, hub.cursor)], hub.cursor
    missed = await hub.replay(user_id, last_id)
    if missed is None:
        return sub, [_frame("reset", {"seq": hub.cursor}, hub.cursor)], hub.cursor
    sent = max([last_id] + [e.seq or 0 for e in missed])
    return sub, [_change(e) for e in missed], sent


# The stream's four facts plus two seams the tests turn.
# pylint: disable-next=too-many-arguments
async def frames(hub: LiveHub, user_id: str, last_id: int | None, expires_at: float,
                 *, clock=time.time, heartbeat_s: float = HEARTBEAT_S):
    """The stream's body: one SSE frame per yield."""
    sub, first, sent = await _start(hub, user_id, last_id)
    try:
        yield f"retry: {RETRY_MS}\n\n"
        for f in first:
            yield f
        while True:
            remaining = expires_at - clock()
            if remaining <= 0:
                yield _frame("expired", {})
                return
            try:
                event = await asyncio.wait_for(sub.queue.get(), min(heartbeat_s, remaining))
            except asyncio.TimeoutError:
                yield ": ping\n\n"
                continue
            if sub.overflowed:
                # Fell behind: drop what is queued and have the browser reload.
                while not sub.queue.empty():
                    sub.queue.get_nowait()
                sub.overflowed, sent = False, hub.cursor
                yield _frame("reset", {"seq": sent}, sent)
                continue
            if (event.seq or 0) <= sent:
                continue
            sent = event.seq or sent
            yield _change(event)
    finally:
        hub.unsubscribe(sub)


def _last_event_id(request: Request, since: int | None) -> int | None:
    if since is not None:
        return since
    raw = request.headers.get("last-event-id")
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


@router.get(
    "",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}},
                     "description": "Server-Sent Events: hello, change, reset, expired."},
               401: AUTH_RESPONSES[401]},
)
async def stream(
    request: Request,
    since: Annotated[int | None, Query(ge=0, description="Resume after this event id "
                                                         "(else Last-Event-ID).")] = None,
):
    auth = request.headers.get("authorization") or ""
    scheme, _, token = auth.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    user_id, expires_at = decode_token(token)
    container = request.app.state.dishka_container
    # A scope of its own, closed before the stream starts: see the module note.
    async with container() as scope:
        users = await scope.get(UserRepository)
        sanction = await users.get_active_sanction(user_id)
    if sanction is not None and sanction.type == "ban":
        raise HTTPException(status_code=401, detail="Account is banned")
    hub = await container.get(LiveHub)
    return StreamingResponse(
        frames(hub, user_id, _last_event_id(request, since), expires_at),
        media_type="text/event-stream", headers=_STREAM_HEADERS,
    )


@router.get("/unseen")
@inject
async def unseen(
    *,
    types: Annotated[str, Query(description="Comma-separated topic types.")] = "data_project,story",
    svc: FromDishka[LiveService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """What changed since the caller last opened it, by someone else (or by
    the assistant for them)."""
    wanted = [t for t in (s.strip() for s in types.split(",")) if t in TOPIC_TYPES]
    return {"items": [c.wire() for c in await svc.unseen(user.id, wanted)]}


class SeenItem(BaseModel):
    entity_type: str = Field(max_length=40)
    entity_id: str = Field(max_length=100)


class SeenRequest(BaseModel):
    items: list[SeenItem] = Field(max_length=200)


@router.post("/seen", status_code=204)
@inject
async def seen(
    body: SeenRequest,
    *,
    svc: FromDishka[LiveService],
    user: Annotated[User, Depends(get_current_user)],
) -> None:
    keys = [(i.entity_type, i.entity_id) for i in body.items if i.entity_type in TRACKED_TYPES]
    await svc.mark_seen(user.id, keys)
