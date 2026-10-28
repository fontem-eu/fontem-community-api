"""Achievements and guided tours. See src/services/achievement_service.py."""
from __future__ import annotations

from typing import Annotated, Literal

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends
from pydantic import BaseModel

from src.api.auth import get_current_user, get_optional_user
from src.api.openapi_responses import RESOURCE_RESPONSES, UuidPath
from src.domain.achievement import CLIENT_REPORTED, TOUR_STATUSES, TOURS
from src.domain.user import User
from src.services.achievement_service import AchievementService

router = APIRouter(prefix="/users", tags=["achievements"], responses=RESOURCE_RESPONSES)

# Subscripting Literal with a tuple names each member, so the schema lists
# the allowed values and anything else is a 422 before the handler runs.
Tour = Literal[TOURS]  # type: ignore[valid-type]
ClientCode = Literal[tuple(sorted(CLIENT_REPORTED))]  # type: ignore[misc]


class TourState(BaseModel):
    status: Literal[TOUR_STATUSES]  # type: ignore[valid-type]


@router.get("/me/onboarding")
@inject
async def my_onboarding(
    *,
    svc: FromDishka[AchievementService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """The caller's badges and the tours they have been through."""
    return await svc.onboarding(user.id)


@router.put("/me/tours/{tour}", status_code=204)
@inject
async def end_tour(
    tour: Tour,
    body: TourState,
    *,
    svc: FromDishka[AchievementService],
    user: Annotated[User, Depends(get_current_user)],
) -> None:
    """Record that a tour was finished or skipped, so no device offers it again."""
    await svc.set_tour(user.id, tour, body.status)


@router.delete("/me/tours", status_code=204)
@inject
async def replay_tours(
    *,
    svc: FromDishka[AchievementService],
    user: Annotated[User, Depends(get_current_user)],
) -> None:
    """Forget every tour, so each is offered again where it starts."""
    await svc.forget_tours(user.id)


@router.post("/me/achievements/{code}")
@inject
async def report_achievement(
    code: ClientCode,
    *,
    svc: FromDishka[AchievementService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """A badge only the browser can see earned — a search, a look at the Atlas."""
    return await svc.report(user.id, code)


@router.get("/{user_id}/achievements", openapi_extra={"security": []})
@inject
async def user_achievements(
    user_id: UuidPath,
    *,
    svc: FromDishka[AchievementService],
    user: Annotated[User | None, Depends(get_optional_user)],
) -> dict:
    """A profile's badges: every one to its owner, the public ones to anyone
    else — signed in or not, like the profile they sit on."""
    return {"items": await svc.for_profile(user_id, viewer_id=user.id if user else None)}
