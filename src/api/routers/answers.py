"""Structured answers: questions answered by the assistant, kept at
/answers/<id>. See src/ask/answers.py for who may do what.

GET    /answers/mine              the caller's answers, newest first
GET    /answers/public            public answers, newest first
GET    /answers/held              answers held by the question check (admins)
GET    /answers/anonymous         what visitors have asked (admins)
POST   /answers/claim             a visitor signed in: their answers become the account's
GET    /answers/{id}              one answer (?revision=n for an earlier one)
POST   /answers/{id}/revise       a new version from feedback, as server-sent events
POST   /answers/{id}/publish      the owner makes it public (the question is checked)
POST   /answers/{id}/unpublish    the owner makes it private again
POST   /answers/{id}/remove       an administrator takes it out of public view
POST   /answers/{id}/restore      an administrator makes it public again
DELETE /answers/{id}              the owner or an administrator deletes it
"""
from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from src.api.auth import get_current_user, get_optional_user
from src.api.openapi_responses import RESOURCE_RESPONSES, UuidPath
from src.api.routers.ask import VisitorKey, refuse_over_cap, spend_allowance, turn_settings
from src.ask.allowance import REVISION, Allowance
from src.ask.answers import MAX_PAGE, Viewer, visitor_hash
from src.ask.question_check import CheckUnavailable
from src.ask.service import AskService, Refused, RevisionRequest
from src.assistant.credential_repository import CredentialRepository
from src.assistant.model_prefs import ModelPreferenceRepository
from src.assistant.spending import DailySpend
from src.domain.user import User
from src.services.authz import Action, AuthorizationService
from src.services.exceptions import Conflict, NotFound, PermissionDenied

router = APIRouter(prefix="/answers", tags=["answers"])

#: Feedback asking for a new version: a few sentences, not a new question.
MAX_FEEDBACK_CHARS = 2_000

_SSE_HEADERS = {"Cache-Control": "no-cache", "Connection": "keep-alive",
                "X-Accel-Buffering": "no"}

_CHECK_UNAVAILABLE = "Dargle can't check this right now. Try again in a few minutes."

ACTION_RESPONSES = {
    **RESOURCE_RESPONSES,
    403: {"description": "The caller may not do this to this answer."},
    409: {"description": "The answer is being written, or has no text yet."},
    422: {"description": "The question check refused it: `detail.message` says why."},
    503: {"description": "The question check is unavailable."},
}


#: How many answers a list call may ask for.
Page = Annotated[int, Query(ge=1, le=MAX_PAGE)]


class ReviseBody(BaseModel):
    feedback: str = Field(..., min_length=3, max_length=MAX_FEEDBACK_CHARS)


class RemoveBody(BaseModel):
    reason: str = Field("", max_length=500)


async def _settings_of(user: User | None, credentials: CredentialRepository,
                       model_prefs: ModelPreferenceRepository, spend: DailySpend):
    """(credential, model preference) for a turn; a visitor has neither. Refuses a
    signed-in user at today's spending cap, for the same reason as the allowance:
    a refusal after start_revision would leave the answer marked as being revised."""
    if user is None:
        return None, None
    credential, preference = await turn_settings(user.id, credentials, model_prefs)
    await refuse_over_cap(spend, user.id, credential, preference)
    return credential, preference


async def viewer_of(user: User | None, authz: AuthorizationService,
                    visitor_key: str | None = None) -> Viewer:
    visitor = visitor_hash(visitor_key)
    if user is None:
        return Viewer(visitor=visitor)
    principal = await authz.principal(user.id)
    return Viewer(user.id, authz.can_do(principal, Action.ANSWERS_MODERATE), visitor)


def _http_error(exc: Exception) -> HTTPException:
    """The HTTP form of what the ask service refuses with."""
    if isinstance(exc, NotFound):
        return HTTPException(status_code=404, detail=exc.message)
    if isinstance(exc, PermissionDenied):
        return HTTPException(status_code=403, detail=exc.message)
    if isinstance(exc, Conflict):
        return HTTPException(status_code=409, detail=exc.message)
    if isinstance(exc, Refused):
        return HTTPException(status_code=422, detail={
            "reason": "check", "message": exc.reason, "categories": exc.categories})
    if isinstance(exc, CheckUnavailable):
        return HTTPException(status_code=503, detail=_CHECK_UNAVAILABLE)
    raise exc


_REFUSALS = (NotFound, PermissionDenied, Conflict, Refused, CheckUnavailable)


@router.get("/mine")
@inject
# The caller, in both its forms, and the page.
# pylint: disable-next=too-many-arguments
async def my_answers(
    *,
    service: FromDishka[AskService],
    authz: FromDishka[AuthorizationService],
    user: Annotated[User | None, Depends(get_optional_user)],
    visitor_key: VisitorKey = None,
    limit: Page = 50,
    before: datetime | None = None,
) -> dict:
    """The caller's questions and answers, most recently changed first: their
    account's, or those of the visitor key they hold."""
    return {"items": await service.mine(await viewer_of(user, authz, visitor_key), limit, before)}


@router.post("/claim")
@inject
async def claim_answers(
    *,
    service: FromDishka[AskService],
    authz: FromDishka[AuthorizationService],
    user: Annotated[User, Depends(get_current_user)],
    visitor_key: VisitorKey = None,
) -> dict:
    """What the caller asked before signing in, made their account's."""
    return {"claimed": await service.claim(await viewer_of(user, authz, visitor_key))}


@router.get("/public")
@inject
async def public_answers(
    *,
    service: FromDishka[AskService],
    limit: Page = 50,
    before: datetime | None = None,
) -> dict:
    """Public answers, most recently published first."""
    return {"items": await service.public(limit, before)}


@router.get("/held", responses={403: {"description": "Administrators only."}})
@inject
async def held_answers(
    *,
    service: FromDishka[AskService],
    authz: FromDishka[AuthorizationService],
    user: Annotated[User, Depends(get_current_user)],
    limit: Page = 50,
) -> dict:
    """Answers the question check held for an administrator."""
    try:
        return {"items": await service.held(await viewer_of(user, authz), limit)}
    except _REFUSALS as exc:
        raise _http_error(exc) from exc


@router.get("/anonymous", responses={403: {"description": "Administrators only."}})
@inject
async def anonymous_answers(
    *,
    service: FromDishka[AskService],
    authz: FromDishka[AuthorizationService],
    user: Annotated[User, Depends(get_current_user)],
    limit: Page = 50,
    before: datetime | None = None,
) -> dict:
    """What visitors have asked, newest first, whatever its visibility."""
    try:
        return {"items": await service.anonymous(await viewer_of(user, authz), limit, before)}
    except _REFUSALS as exc:
        raise _http_error(exc) from exc


@router.get("/{answer_id}", responses=RESOURCE_RESPONSES)
@inject
# The caller, in both its forms, and what they asked for.
# pylint: disable-next=too-many-arguments
async def get_answer(
    answer_id: UuidPath,
    *,
    service: FromDishka[AskService],
    authz: FromDishka[AuthorizationService],
    user: Annotated[User | None, Depends(get_optional_user)],
    visitor_key: VisitorKey = None,
    revision: Annotated[int | None, Query(ge=1)] = None,
) -> dict:
    """One answer: its current revision, or the one asked for, and its history.
    404 for an answer the caller may not see, exactly as for none."""
    try:
        return await service.get(answer_id, await viewer_of(user, authz, visitor_key), revision)
    except _REFUSALS as exc:
        raise _http_error(exc) from exc


@router.post(
    "/{answer_id}/revise",
    response_class=StreamingResponse,
    responses={
        **ACTION_RESPONSES,
        200: {"description": "Server-sent event stream of the new version.",
              "content": {"text/event-stream": {}}},
        429: {"description": "The caller's allowance or daily spending cap is reached."},
    },
)
@inject
# The arguments of a turn plus the authorization service.
# pylint: disable-next=too-many-arguments
async def revise_answer(
    request: Request,
    answer_id: UuidPath,
    body: ReviseBody,
    *,
    service: FromDishka[AskService],
    authz: FromDishka[AuthorizationService],
    spends: FromDishka[Allowance],
    credentials: FromDishka[CredentialRepository],
    model_prefs: FromDishka[ModelPreferenceRepository],
    spend: FromDishka[DailySpend],
    user: Annotated[User | None, Depends(get_optional_user)],
    visitor_key: VisitorKey = None,
):
    """Ask the assistant for a new version of the answer, with feedback: its
    owner, or an administrator. A visitor spends one of their allowance."""
    if user is None:
        # Spent first: a refusal after start_revision would leave the answer
        # marked as being revised, and the feedback check is a model call too.
        await spend_allowance(spends, request, REVISION)
    req = RevisionRequest(body.feedback, await viewer_of(user, authz, visitor_key),
                          *await _settings_of(user, credentials, model_prefs, spend),
                          locale=request.query_params.get("lang"))
    try:
        answer = await service.start_revision(answer_id, req)
    except _REFUSALS as exc:
        raise _http_error(exc) from exc

    async def generator() -> AsyncGenerator[str, None]:
        async for line in service.revise(answer, req):
            yield line
        yield "event: done\ndata: {}\n\n"

    return StreamingResponse(generator(), media_type="text/event-stream", headers=_SSE_HEADERS)


@router.post("/{answer_id}/publish", responses=ACTION_RESPONSES)
@inject
async def publish_answer(
    answer_id: UuidPath,
    *,
    service: FromDishka[AskService],
    authz: FromDishka[AuthorizationService],
    user: Annotated[User | None, Depends(get_optional_user)],
    visitor_key: VisitorKey = None,
) -> dict:
    """Make one's own answer public. The question is checked first; a question
    the check holds waits for an administrator ("pending")."""
    try:
        return await service.publish(answer_id, await viewer_of(user, authz, visitor_key))
    except _REFUSALS as exc:
        raise _http_error(exc) from exc


@router.post("/{answer_id}/unpublish", responses=ACTION_RESPONSES)
@inject
async def unpublish_answer(
    answer_id: UuidPath,
    *,
    service: FromDishka[AskService],
    authz: FromDishka[AuthorizationService],
    user: Annotated[User | None, Depends(get_optional_user)],
    visitor_key: VisitorKey = None,
) -> dict:
    """Make one's own answer private again."""
    try:
        return await service.unpublish(answer_id, await viewer_of(user, authz, visitor_key))
    except _REFUSALS as exc:
        raise _http_error(exc) from exc


@router.post("/{answer_id}/remove", responses=ACTION_RESPONSES)
@inject
async def remove_answer(
    answer_id: UuidPath,
    body: RemoveBody,
    *,
    service: FromDishka[AskService],
    authz: FromDishka[AuthorizationService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Take an answer out of public view (administrators)."""
    try:
        return await service.remove(answer_id, await viewer_of(user, authz), body.reason)
    except _REFUSALS as exc:
        raise _http_error(exc) from exc


@router.post("/{answer_id}/restore", responses=ACTION_RESPONSES)
@inject
async def restore_answer(
    answer_id: UuidPath,
    *,
    service: FromDishka[AskService],
    authz: FromDishka[AuthorizationService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Make a held or removed answer public (administrators)."""
    try:
        return await service.restore(answer_id, await viewer_of(user, authz))
    except _REFUSALS as exc:
        raise _http_error(exc) from exc


@router.delete("/{answer_id}", status_code=204,
               responses={k: v for k, v in ACTION_RESPONSES.items() if k >= 400})
@inject
async def delete_answer(
    answer_id: UuidPath,
    *,
    service: FromDishka[AskService],
    authz: FromDishka[AuthorizationService],
    user: Annotated[User | None, Depends(get_optional_user)],
    visitor_key: VisitorKey = None,
) -> None:
    """Delete an answer and every version of it: its owner, or an administrator."""
    try:
        await service.delete(answer_id, await viewer_of(user, authz, visitor_key))
    except _REFUSALS as exc:
        raise _http_error(exc) from exc
