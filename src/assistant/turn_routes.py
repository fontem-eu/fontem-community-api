"""HTTP routes for turns that outlive their request (src/assistant/turns.py).

The chat stream (router.py) starts a signed-in turn here and follows it; the
routes below let the panel reconnect to it from any event, or stop it. Kept
apart from router.py, which holds the conversation and settings routes.
"""
# NOTE: no ``from __future__ import annotations``, as in router.py: FastAPI
# needs the models resolvable at startup.
from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from src.api.auth import get_current_user
from src.api.openapi_responses import RESOURCE_RESPONSES, UuidPath
from src.assistant.service import ChatRequest
from src.assistant.turns import TurnInProgress, TurnRecord, TurnRunner
from src.domain.user import User

router = APIRouter(prefix="/assist", tags=["assist"], responses=RESOURCE_RESPONSES)

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


class ActiveTurn(BaseModel):
    """A turn still running in a conversation: follow it at
    /assist/turns/{turn_id}/events."""

    turn_id: str
    #: The number of its last event so far.
    last_seq: int


async def turn_stream(runner: TurnRunner, req: ChatRequest) -> StreamingResponse:
    """Start a signed-in turn and follow it: a `turn` event naming it, then its
    numbered events. 409 while another turn runs in the same conversation."""
    try:
        record = await runner.start(req)
    except TurnInProgress as exc:
        raise HTTPException(status_code=409, detail={
            "reason": "turn_running", "turn_id": exc.turn_id}) from exc
    return StreamingResponse(runner.follow(record.id, announce=True),
                             media_type="text/event-stream", headers=SSE_HEADERS)


async def _own_turn(runner: TurnRunner, turn_id: str, user: User) -> TurnRecord:
    """The turn, if it is this user's. Someone else's is not found, the same
    as one that does not exist."""
    record = await runner.store.get(turn_id)
    if record is None or record.user_id != user.id:
        raise HTTPException(status_code=404, detail="No such turn.")
    return record


@router.get(
    "/turns/{turn_id}/events",
    response_class=StreamingResponse,
    # Written out, not shared through a constant: SonarQube (S8415) reads the
    # literal to see that the 404 `_own_turn` raises is documented.
    responses={
        404: {"description": "No such turn, or not this user's."},
        200: {"description": ("Server-sent event stream of the turn's events numbered "
                              "above `after`, then each new one, until it ends."),
              "content": {"text/event-stream": {}}},
    },
)
@inject
async def follow_turn(
    turn_id: UuidPath,
    *,
    runner: FromDishka[TurnRunner],
    user: Annotated[User, Depends(get_current_user)],
    after: Annotated[int, Query(ge=0)] = 0,
):
    """Read a turn from event `after` on: to reconnect to one still running, or
    read back one that finished while nobody was watching. Closing this stream
    does nothing to the turn."""
    await _own_turn(runner, turn_id, user)
    return StreamingResponse(runner.follow(turn_id, after),
                             media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/turns/{turn_id}/stop", status_code=202,
             responses={404: {"description": "No such turn, or not this user's."}})
@inject
async def stop_turn(
    turn_id: UuidPath,
    *,
    runner: FromDishka[TurnRunner],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Stop a running turn. It ends within a few seconds with a `stopped` event,
    keeping what it had written. A turn that already ended is left as it is."""
    record = await _own_turn(runner, turn_id, user)
    if not record.running:
        return {"turn_id": turn_id, "status": record.status}
    await runner.stop(turn_id)
    return {"turn_id": turn_id, "status": "stopping"}
