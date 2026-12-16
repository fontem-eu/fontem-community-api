"""Ask Dargle: the search bar's questions, answered. See src/ask.

POST /ask/route     which kind of answer a query gets (cheap; no model run)
POST /ask/stream    the answer, as server-sent events; it is kept as a
                    structured answer at /answers/<id> (src/api/routers/answers.py)
GET  /ask/allowance what is left of the caller's allowance

Open to signed-out visitors, who get a small allowance per address
(src/ask/allowance.py); lookups spend nothing, and signed-in users have no quota.
"""
from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from src.api.auth import JWT_SECRET, get_optional_user
from src.api.rate_limit import ask_route_allowed, client_ip
from src.ask.allowance import QUESTION, Allowance, subject_of
from src.ask.answers import visitor_hash
from src.ask.claims import ClaimExtractor, ClaimsUnavailable, ask_message
from src.ask.routing import ANSWERED, Route, RouteDecision
from src.ask.service import AskRequest, AskService, ask_model_for
from src.assistant.credential_repository import CredentialRepository
from src.assistant.credentials import CredentialEncryptionUnavailable
from src.assistant.model_prefs import ModelPreferenceRepository
from src.assistant.spending import DailySpend, spend_cap_refusal
from src.domain.user import User
from src.api.http_errors import CodedHTTPException

router = APIRouter(prefix="/ask", tags=["ask"])

#: The key of a visitor's browser, which makes their answers theirs.
VisitorKey = Annotated[str | None, Header(alias="X-Visitor-Key", max_length=128)]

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


class AskClaimsBody(BaseModel):
    #: In the language it was said or written, not a translation of it: a
    #: translation can change a figure. The claims come back in English.
    text: str = Field(..., min_length=1, max_length=20_000)
    #: When it was said or published, "2026-02-12": resolves "last year".
    said_on: str = Field("", max_length=40)
    source_url: str = Field("", max_length=2_000)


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
        raise CodedHTTPException(429, "Too many queries from this address.", code="ask_rate_limited")
    return (await service.route(body.query, body.quote)).as_dict()


@router.post("/claims", responses={
    429: {"description": "Too many queries from this address, or a visitor's allowance spent."},
    503: {"description": "The model could not list the claims."}})
@inject
async def list_claims(
    request: Request,
    body: AskClaimsBody,
    *,
    extractor: FromDishka[ClaimExtractor],
    spends: FromDishka[Allowance],
    user: Annotated[User | None, Depends(get_optional_user)],
) -> dict:
    """Step one of checking a text: its checkable claims, each restated to stand
    alone, with the open question to ask about it, whether Dargle's data could
    settle it, and the message that asks it as a fact check (POST /ask/stream
    with route fact_check)."""
    if not ask_route_allowed(request):
        raise CodedHTTPException(429, "Too many queries from this address.", code="ask_rate_limited")
    if user is None:
        await spend_allowance(spends, request, QUESTION)
    try:
        claims = await extractor.extract(body.text, body.said_on, body.source_url)
    except ClaimsUnavailable as exc:
        raise CodedHTTPException(503, "The claims could not be listed now.",
                                 code="claims_unavailable") from exc
    return {"claims": [{**c.as_dict(), "ask": ask_message(c, body.said_on, body.source_url)}
                       for c in claims]}


@router.get("/allowance")
@inject
async def allowance(
    request: Request,
    *,
    spends: FromDishka[Allowance],
    user: Annotated[User | None, Depends(get_optional_user)],
) -> dict:
    """What is left of a visitor's questions. Signed-in users have no quota."""
    if user is not None:
        return {"signed_in": True, "unlimited": True}
    status = await spends.status(_subject(request))
    return {"signed_in": False, "unlimited": False, **status.as_dict()}


@router.post(
    "/stream",
    response_class=StreamingResponse,
    responses={
        200: {"description": "Server-sent event stream of the answer.",
              "content": {"text/event-stream": {}}},
        429: {"description": "The caller's allowance or daily spending cap is reached."},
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
    spends: FromDishka[Allowance],
    credentials: FromDishka[CredentialRepository],
    model_prefs: FromDishka[ModelPreferenceRepository],
    spend: FromDishka[DailySpend],
    user: Annotated[User | None, Depends(get_optional_user)],
    visitor_key: VisitorKey = None,
):
    """Route the query and, for a question or a claim, answer it."""
    if body.route is not None and body.route in ANSWERED:
        decision = RouteDecision(body.route, 1.0, "user", "asked for by the reader")
    else:
        decision = await service.route(body.query, body.quote)

    user_id = user.id if user else None
    credential, preference = None, None
    if decision.route in ANSWERED:
        if user is None:
            await spend_allowance(spends, request, QUESTION)
        else:
            credential, preference = await turn_settings(user.id, credentials, model_prefs)
            await refuse_over_cap(spend, user.id, credential, preference)

    req = AskRequest(query=body.query, quote=body.quote, source_url=body.source_url,
                     user_id=user_id, visitor=visitor_hash(visitor_key),
                     locale=request.query_params.get("lang"),
                     credential=credential, model_preference=preference)

    async def generator() -> AsyncGenerator[str, None]:
        async for line in service.answer(req, decision):
            yield line
        yield "event: done\ndata: {}\n\n"

    return StreamingResponse(generator(), media_type="text/event-stream", headers=_SSE_HEADERS)


def _subject(request: Request) -> str:
    return subject_of(client_ip(request), JWT_SECRET)


async def spend_allowance(spends: Allowance, request: Request, kind: str) -> None:
    """Spend one of a visitor's, or refuse with 429."""
    refused = await spends.spend(_subject(request), kind)
    if refused is not None:
        raise HTTPException(status_code=429, detail={
            "reason": "ask_allowance",
            "message": "You have used your free questions for now. Sign in to ask more.",
            "window": refused.window.name,
            "reset_at": int(refused.reset_at.timestamp()) if refused.reset_at else None,
        })


async def refuse_over_cap(spend: DailySpend, user_id: str, credential,
                          preference: str | None) -> None:
    """Refuse with 429 a signed-in user who has reached today's spending cap."""
    reset_at = await spend.refusal(user_id, credential,
                                   ask_model_for(preference, anonymous=False))
    if reset_at is not None:
        raise spend_cap_refusal(reset_at)


async def turn_settings(user_id: str, credentials: CredentialRepository,
                         model_prefs: ModelPreferenceRepository):
    """The caller's own key and model preference, resolved as for a chat turn."""
    try:
        credential = await credentials.get_secret_for_turn(user_id)
    except CredentialEncryptionUnavailable:
        credential = None
    return credential, await model_prefs.get(user_id)
