"""The bell: a user's notifications. See src/services/notification_service.py."""
from __future__ import annotations

from datetime import datetime
from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from src.api.auth import get_current_user
from src.api.openapi_responses import AUTH_RESPONSES
from src.domain.user import User
from src.services.notification_service import MAX_PAGE, PAGE, NotificationService

router = APIRouter(prefix="/notifications", tags=["notifications"], responses=AUTH_RESPONSES)


def _cursor(before: str | None) -> tuple[datetime, str] | None:
    if not before:
        return None
    stamp, _, row_id = before.partition("|")
    try:
        return datetime.fromisoformat(stamp), row_id
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="bad cursor") from exc


@router.get("", responses={422: {"description": "A `before` cursor that is not one."}})
@inject
async def list_notifications(
    *,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = PAGE,
    before: Annotated[str | None, Query(max_length=120)] = None,
    svc: FromDishka[NotificationService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Newest first, with the unread count and a cursor for the next page."""
    return await svc.list(user.id, limit=limit, before=_cursor(before))


@router.get("/unread")
@inject
async def unread(
    *,
    svc: FromDishka[NotificationService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    return {"unread": await svc.unread(user.id)}


class ReadRequest(BaseModel):
    ids: list[str] = Field(default_factory=list, max_length=100)
    discussion_id: str | None = Field(default=None, max_length=100)
    all: bool = False


@router.post("/read")
@inject
async def mark_read(
    body: ReadRequest,
    *,
    svc: FromDishka[NotificationService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Mark some read — by id, every one about a discussion, or all — and
    return what is still unread."""
    return {"unread": await svc.mark_read(
        user.id, ids=body.ids or None, discussion_id=body.discussion_id,
        everything=body.all)}
