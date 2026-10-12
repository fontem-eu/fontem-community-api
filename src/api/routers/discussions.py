"""Discussions: threads on an entity, posts in them, voices, reports.

Reading is open to everyone, signed in or not, for what is published; a
signed-in author also sees their own posts while they wait for the check,
and why one was blocked. Everything that writes needs a verified account.

A new post answers 201 with ``status: "pending"``: the moderation worker
reads it next, usually within seconds, and the composer polls
``GET /discussions/posts/{id}`` until the status changes.
"""
from __future__ import annotations

from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from pydantic import BaseModel, Field

from src.api.auth import get_current_user, get_optional_user
from src.api.openapi_responses import RESOURCE_RESPONSES, UuidPath
from src.api.rate_limit import limiter, scaled
from src.api.schemas.text import Label
from src.domain.discussion import MAX_APPEAL, MAX_BODY, MAX_CAPTION, MAX_TITLE
from src.domain.user import User
from src.services.discussion_photo_service import DiscussionPhotoService
from src.services.discussion_service import DiscussionService

router = APIRouter(
    prefix="/discussions", tags=["discussions"],
    responses={**RESOURCE_RESPONSES,
               429: {"description": "Posting paused: a cooldown, too many posts "
                                    "waiting for their check, or the hourly limit."}},
)

_OPEN = {"security": []}
EntityId = Annotated[str, Query(min_length=1, max_length=200)]


class StartRequest(BaseModel):
    entity_type: str = Field(max_length=20)
    entity_id: str = Field(min_length=1, max_length=200)
    title: Label = Field(max_length=MAX_TITLE)
    body: str = Field(max_length=MAX_BODY)


class CommentRequest(BaseModel):
    body: str = Field(max_length=MAX_BODY)
    reply_to: str | None = Field(default=None, max_length=64)


class ReportRequest(BaseModel):
    reason: str = Field(max_length=40)
    details: str = Field(default="", max_length=1000)


class AppealRequest(BaseModel):
    note: str = Field(max_length=MAX_APPEAL)


class DecisionRequest(BaseModel):
    decision: str = Field(max_length=20)  # publish, block, remove
    reason: str = Field(default="", max_length=500)


class PhotoDecisionRequest(BaseModel):
    decision: str = Field(max_length=20)  # approve, reject, remove
    reason: str = Field(default="", max_length=500)


def _uid(user: User | None) -> str | None:
    return user.id if user is not None else None


# ── reading (open) ───────────────────────────────────────────


@router.get("", openapi_extra=_OPEN)
@inject
# pylint: disable-next=too-many-arguments,too-many-positional-arguments
async def list_discussions(
    entity_type: Annotated[str, Query(max_length=20)],
    entity_id: EntityId,
    sort: Annotated[str, Query(max_length=10)] = "voices",
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    *,
    svc: FromDishka[DiscussionService],
    user: Annotated[User | None, Depends(get_optional_user)],
) -> dict:
    """The discussions on one entity: most voices first, or most recent."""
    return await svc.list_for_entity(_uid(user), entity_type, entity_id,
                                     sort=sort, limit=limit, offset=offset)


@router.get("/recent", openapi_extra=_OPEN)
@inject
async def recent_discussions(
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    *,
    svc: FromDishka[DiscussionService],
) -> dict:
    """Published discussions anywhere on the site, most recently active first."""
    return await svc.recent(limit=limit, offset=offset)


@router.get("/counts", openapi_extra=_OPEN)
@inject
async def discussion_counts(
    entity_type: Annotated[str, Query(max_length=20)],
    ids: Annotated[str, Query(max_length=20_000)],
    *,
    svc: FromDishka[DiscussionService],
) -> dict:
    """Published discussions per entity, for a comma-separated list of ids."""
    wanted = [i.strip() for i in ids.split(",") if i.strip()]
    return await svc.counts(entity_type, wanted)


@router.get("/posting-status")
@inject
async def posting_status(
    *,
    svc: FromDishka[DiscussionService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Whether the caller may post now, and if not, why and until when."""
    return await svc.posting_status(user.id)


@router.get("/moderation/queue")
@inject
async def moderation_queue(
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    *,
    svc: FromDishka[DiscussionService],
    photos: FromDishka[DiscussionPhotoService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Moderators: held posts (appeals first), reported posts, photos
    waiting for approval, and authors blocked repeatedly this week."""
    queue = await svc.queue(user.id, limit=limit)
    queue["photos"] = await photos.queue(user.id, limit=limit)
    return queue


@router.post("/moderation/posts/{post_id}")
@inject
async def moderation_decide(
    post_id: UuidPath,
    body: DecisionRequest,
    *,
    svc: FromDishka[DiscussionService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Moderators: publish, block or remove a post."""
    return await svc.decide(user.id, post_id, body.decision, body.reason)


@router.get("/posts/{post_id}")
@inject
async def get_post(
    post_id: UuidPath,
    *,
    svc: FromDishka[DiscussionService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """One post as the caller may see it — its author polls this while the
    check runs."""
    return await svc.post(user.id, post_id)


@router.get("/following")
@inject
async def following(
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    *,
    svc: FromDishka[DiscussionService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """The discussions you follow — ones you started or commented in, and
    ones you chose to — with how many posts are new since you last looked."""
    return await svc.following(user.id, limit=limit, offset=offset)


@router.get("/{discussion_id}", openapi_extra=_OPEN)
@inject
async def get_discussion(
    discussion_id: UuidPath,
    *,
    svc: FromDishka[DiscussionService],
    photos: FromDishka[DiscussionPhotoService],
    user: Annotated[User | None, Depends(get_optional_user)],
) -> dict:
    """A discussion with its posts, and each post's photos."""
    return await photos.attach(await svc.thread(_uid(user), discussion_id), _uid(user))


# ── writing ──────────────────────────────────────────────────


@router.post("", status_code=201)
@limiter.limit(scaled("30/hour"))
@inject
async def start_discussion(
    request: Request,  # pylint: disable=unused-argument  # slowapi reads it
    body: StartRequest,
    *,
    svc: FromDishka[DiscussionService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Start a discussion on an entity. It waits for its check (pending)."""
    return await svc.start(user.id, body.entity_type, body.entity_id, body.title, body.body)


@router.post("/{discussion_id}/posts", status_code=201)
@limiter.limit(scaled("60/hour"))
@inject
async def add_post(
    request: Request,  # pylint: disable=unused-argument  # slowapi reads it
    discussion_id: UuidPath,
    body: CommentRequest,
    *,
    svc: FromDishka[DiscussionService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Comment in a discussion, or reply to a comment. Waits for its check."""
    return await svc.comment(user.id, discussion_id, body.body, body.reply_to)


@router.post("/{discussion_id}/voice")
@inject
async def toggle_voice(
    discussion_id: UuidPath,
    *,
    svc: FromDishka[DiscussionService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Give a discussion your voice, or take it back."""
    return await svc.voice(user.id, discussion_id)


@router.post("/{discussion_id}/follow")
@inject
async def toggle_follow(
    discussion_id: UuidPath,
    *,
    svc: FromDishka[DiscussionService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Follow a discussion, or stop following it."""
    return await svc.follow(user.id, discussion_id)


@router.delete("/posts/{post_id}")
@inject
async def remove_post(
    post_id: UuidPath,
    *,
    svc: FromDishka[DiscussionService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Remove a post: its author, or a moderator."""
    return await svc.remove(user.id, post_id)


@router.post("/posts/{post_id}/report")
@limiter.limit(scaled("60/hour"))
@inject
async def report_post(
    request: Request,  # pylint: disable=unused-argument  # slowapi reads it
    post_id: UuidPath,
    body: ReportRequest,
    *,
    svc: FromDishka[DiscussionService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Report a post to the moderators."""
    return await svc.report(user.id, post_id, body.reason, body.details)


@router.post("/posts/{post_id}/appeal")
@inject
async def appeal_post(
    post_id: UuidPath,
    body: AppealRequest,
    *,
    svc: FromDishka[DiscussionService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Ask a moderator to look again at your blocked post. Once per post."""
    return await svc.appeal(user.id, post_id, body.note)


# ── photos ───────────────────────────────────────────────────


@router.post(
    "/posts/{post_id}/photos", status_code=201,
    responses={400: {"description": "Not a JPEG/PNG/WebP image, too large, or the "
                                    "post already carries five photos."}},
)
@limiter.limit(scaled("60/hour"))
@inject
# pylint: disable-next=too-many-arguments,too-many-positional-arguments
async def upload_photo(
    request: Request,  # pylint: disable=unused-argument  # slowapi reads it
    post_id: UuidPath,
    *,
    file: Annotated[UploadFile, File(...)],
    caption: Annotated[Label, Form(max_length=MAX_CAPTION)] = "",
    photos: FromDishka[DiscussionPhotoService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Add a photo to your post. It is cleaned (re-encoded, metadata and
    location stripped, virus-scanned) and waits for a moderator before
    anyone else sees it."""
    return await photos.upload(user.id, post_id, await file.read(), caption)


@router.delete("/photos/{photo_id}")
@inject
async def remove_photo(
    photo_id: UuidPath,
    *,
    photos: FromDishka[DiscussionPhotoService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Remove a photo: its author, or a moderator."""
    return await photos.remove(user.id, photo_id)


@router.post("/moderation/photos/{photo_id}")
@inject
async def moderation_decide_photo(
    photo_id: UuidPath,
    body: PhotoDecisionRequest,
    *,
    photos: FromDishka[DiscussionPhotoService],
    user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Moderators: approve, reject or remove a photo."""
    return await photos.decide(user.id, photo_id, body.decision, body.reason)
