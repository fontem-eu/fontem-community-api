"""Ask Dargle: the search bar's questions, answered. See src/ask.

POST /ask/route     which kind of answer a query gets (cheap; no model run)
POST /ask/stream    the answer, as server-sent events
GET  /ask/allowance what is left of the caller's allowance
GET  /ask/{id}      one of the caller's answers, after the page is gone
POST /ask/{id}/story  that answer written down as a draft data story

Open to signed-out visitors, who get a small daily allowance of answers per
address (rate_limit.ASK_ANON_LIMIT); lookups spend nothing.
"""
from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from src.api.auth import get_current_user, get_optional_user
from src.api.openapi_responses import RESOURCE_RESPONSES, UuidPath
from src.api.rate_limit import ask_allowance, ask_allowed, ask_route_allowed
from src.ask.routing import ANSWERED, Route, RouteDecision
from src.ask.service import AskRequest, AskService
from src.assistant.credential_repository import CredentialRepository
from src.assistant.credentials import CredentialEncryptionUnavailable
from src.assistant.model_prefs import ModelPreferenceRepository
from src.domain.user import User
from src.services.exceptions import NotFound

router = APIRouter(prefix="/ask", tags=["ask"])

#: The question itself. Longer is not a search-bar query.
MAX_QUERY_CHARS = 1_000
#: Text selected on a page to be checked.
MAX_QUOTE_CHARS = 4_000


class AskRouteBody(BaseModel):
    query: str = Field(..., min_length=1, max_length=MAX_QUERY_CHARS)
    quote: str = Field("", max_length=MAX_QUOTE_CHARS)


class AskStreamBody(AskRouteBody):
    source_url: str = Field("", max_length=2_000)
    #: The reader overriding the router ("Ask Dargle instead" on a lookup).
    #: Only the answered routes can be asked for.
    route: Route | None = None


_SSE_HEADERS = {"Cache-Control": "no-cache", "Connection": "keep-alive",
                "X-Accel-Buffering": "no"}


@router.post("/route", responses={429: {"description": "Too many queries from this address."}})
@inject
async def route_query(
    request: Request,
    body: AskRouteBody,
    *,
    service: FromDishka[AskService],
) -> dict:
    """Which kind of answer this query gets. Runs no model."""
    if not ask_route_allowed(request):
        raise HTTPException(status_code=429, detail="Too many queries from this address.")
    return (await service.route(body.query, body.quote)).as_dict()


@router.get("/allowance")
async def allowance(
    request: Request,
    user: Annotated[User | None, Depends(get_optional_user)],
) -> dict:
    """What is left of the caller's answers for the current window."""
    return {"signed_in": user is not None, **ask_allowance(request, user.id if user else None)}


@router.post(
    "/stream",
    response_class=StreamingResponse,
    responses={
        200: {"description": "Server-sent event stream of the answer.",
              "content": {"text/event-stream": {}}},
        429: {"description": "The caller's allowance of answers is spent."},
    },
)
@inject
# The same arguments a chat turn resolves, plus the ask service.
# pylint: disable-next=too-many-arguments
async def stream_answer(
    request: Request,
    body: AskStreamBody,
    *,
    service: FromDishka[AskService],
    credentials: FromDishka[CredentialRepository],
    model_prefs: FromDishka[ModelPreferenceRepository],
    user: Annotated[User | None, Depends(get_optional_user)],
):
    """Route the query and, for a question or a claim, answer it."""
    if body.route is not None and body.route in ANSWERED:
        decision = RouteDecision(body.route, 1.0, "user", "asked for by the reader")
    else:
        decision = await service.route(body.query, body.quote)

    user_id = user.id if user else None
    credential, preference = None, None
    if decision.route in ANSWERED:
        _spend_allowance(request, user_id)
        if user is not None:
            credential, preference = await _turn_settings(user.id, credentials, model_prefs)

    req = AskRequest(query=body.query, quote=body.quote, source_url=body.source_url,
                     user_id=user_id, credential=credential, model_preference=preference)

    async def generator() -> AsyncGenerator[str, None]:
        async for line in service.answer(req, decision):
            yield line
        yield "event: done\ndata: {}\n\n"

    return StreamingResponse(generator(), media_type="text/event-stream", headers=_SSE_HEADERS)


def _spend_allowance(request: Request, user_id: str | None) -> None:
    """Spend one answer, or refuse with 429. Only an answer spends: a lookup
    costs nothing."""
    if ask_allowed(request, user_id):
        return
    left = ask_allowance(request, user_id)
    raise HTTPException(status_code=429, detail={
        "reason": "ask_allowance",
        "message": ("You have used today's free answers. Sign in for more."
                    if user_id is None else "Too many answers in a short time."),
        "reset_at": left.get("reset_at"),
    })


async def _turn_settings(user_id: str, credentials: CredentialRepository,
                         model_prefs: ModelPreferenceRepository):
    """The caller's own key and model preference, resolved as for a chat turn."""
    try:
        credential = await credentials.get_secret_for_turn(user_id)
    except CredentialEncryptionUnavailable:
        credential = None
    return credential, await model_prefs.get(user_id)


@router.get("/{ask_id}", responses=RESOURCE_RESPONSES)
@inject
async def get_answer(
    ask_id: UuidPath,
    *,
    service: FromDishka[AskService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """One of the caller's answers. 404 for someone else's, as for none."""
    try:
        return await service.get(ask_id, user.id)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc


@router.post("/{ask_id}/story", responses=RESOURCE_RESPONSES)
@inject
async def write_story(
    ask_id: UuidPath,
    *,
    service: FromDishka[AskService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """The answer as a draft data story: the one already written, or a new one."""
    try:
        story_id = await service.story_for(ask_id, user.id)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc
    return {"story_id": story_id, "path": f"/stories/{story_id}"}
