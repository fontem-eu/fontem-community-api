"""Administration: what the assistant was asked and what it said.

Read-only and admin-only. The authorisation lives in AiAuditService, so a second
route reaching the same record could not skip it; this module only shapes the
request and the response.
"""
from __future__ import annotations

from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, Query

from src.api.auth import get_current_user
from src.api.openapi_responses import RESOURCE_RESPONSES
from src.domain.ai_audit import MAX_PAGE_SIZE, SUMMARY_MAX_DAYS, AiAuditFilter, AiInteraction
from src.domain.user import User
from src.services.ai_audit_service import AiAuditService

router = APIRouter(tags=["admin"], responses=RESOURCE_RESPONSES)

#: How much of the question and the reply a list row carries; the whole of
#: both is one click away.
PREVIEW_CHARS = 280


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _cut(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit].rstrip() + "…"


def _row_json(item: AiInteraction) -> dict:
    """A list row, field by field: a column added to the record should take a
    deliberate edit here to reach the wire."""
    return {
        "id": item.id,
        "created_at": _iso(item.created_at),
        "surface": item.surface,
        "asker": item.asker,
        "user": ({"id": item.user_id, "email": item.user_email, "name": item.user_name}
                 if item.user_id else None),
        "question": _cut(item.question, PREVIEW_CHARS),
        "reply": _cut(item.reply, PREVIEW_CHARS),
        "model": item.model,
        "locale": item.locale,
        "tools": len(item.tools),
        "cost_micro_eur": item.cost_micro_eur,
        "duration_ms": item.duration_ms,
        "status": item.status,
        "route": item.details.get("route"),
        "answer_id": item.answer_id,
    }


def _detail_json(item: AiInteraction) -> dict:
    return {
        **_row_json(item),
        "finished_at": _iso(item.finished_at),
        "question": item.question,
        "reply": item.reply,
        "details": item.details,
        "tools": item.tools,
        "tokens_in": item.tokens_in,
        "tokens_out": item.tokens_out,
        "tokens_cached": item.tokens_cached,
        "error": item.error,
        "conversation_key": item.conversation_key,
        "ask_id": item.ask_id,
    }


@router.get("/admin/ai/summary")
@inject
async def ai_summary(
    *,
    svc: FromDishka[AiAuditService],
    user: Annotated[User, Depends(get_current_user)],
    days: Annotated[int, Query(ge=1, le=SUMMARY_MAX_DAYS)] = 30,
) -> dict:
    return await svc.summary(user.id, days=days)


# One query parameter per filter the list offers.
@router.get("/admin/ai/interactions")
@inject
async def list_ai_interactions(  # pylint: disable=too-many-arguments
    *,
    svc: FromDishka[AiAuditService],
    user: Annotated[User, Depends(get_current_user)],
    surface: Annotated[str | None, Query()] = None,
    asker: Annotated[str | None, Query()] = None,
    status: Annotated[str | None, Query()] = None,
    user_id: Annotated[str | None, Query()] = None,
    q: Annotated[str | None, Query()] = None,
    before: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 50,
) -> dict:
    flt = AiAuditFilter(surface=surface or None, asker=asker or None, status=status or None,
                        user_id=user_id or None, text=(q or "").strip() or None)
    rows, nxt = await svc.page(user.id, flt=flt, before=before, limit=limit)
    return {"interactions": [_row_json(r) for r in rows], "next": nxt}


@router.get("/admin/ai/interactions/{interaction_id}")
@inject
async def get_ai_interaction(
    *,
    interaction_id: str,
    svc: FromDishka[AiAuditService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    return _detail_json(await svc.get(user.id, interaction_id))
