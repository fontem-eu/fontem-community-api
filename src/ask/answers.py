"""Structured answers: who may see one, who may do what to it, and where
they are kept.

An answer is written by the assistant alone (AnswerModel, AnswerRevisionModel).
People act on it, never in it:

==============  ===============================  ==============================
                a signed-in user's answer        a visitor's answer (no owner)
==============  ===============================  ==============================
starts as       private                          public (pending when the
                                                 question check holds it)
read            owner; anyone once public        anyone with the link
publish         owner (the question is checked)  -
unpublish       owner                            -
revise          owner; an administrator          an administrator only
remove/restore  an administrator                 an administrator
delete          owner; an administrator          an administrator
==============  ===============================  ==============================

"pending" is an answer held for an administrator by the question check. A
visitor's pending answer can still be read at its address, by the visitor who
asked and anyone they give it to, but it is listed nowhere and not indexed;
a signed-in user's pending answer stays theirs until an administrator lets it
out. "removed" is an answer an administrator took down: its owner and the
administrators can still read it, nobody else.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.infra.postgres.models import AnswerModel, AnswerRevisionModel

PRIVATE, PENDING, PUBLIC, REMOVED = "private", "pending", "public", "removed"
VISIBILITIES = (PRIVATE, PENDING, PUBLIC, REMOVED)

#: How many answers one list call returns at most.
MAX_PAGE = 100


def is_uuid(value: str) -> bool:
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class Viewer:
    """Who is asking: a user id (None for a visitor) and whether they are an
    administrator of answers."""
    user_id: str | None = None
    admin: bool = False

    def owns(self, answer: AnswerModel) -> bool:
        return answer.owner_id is not None and self.user_id == answer.owner_id


def can_view(answer: AnswerModel, viewer: Viewer) -> bool:
    if viewer.admin or viewer.owns(answer):
        return True
    if answer.visibility == PUBLIC:
        return True
    # A visitor's held answer: the visitor who asked has only its address.
    return answer.visibility == PENDING and answer.owner_id is None


def permissions(answer: AnswerModel, viewer: Viewer) -> dict[str, bool]:
    """What this viewer may do to this answer, for the page's buttons and the
    endpoints' checks alike."""
    owner = viewer.owns(answer)
    return {
        "revise": viewer.admin or (owner and answer.visibility != REMOVED),
        "publish": owner and answer.visibility == PRIVATE,
        "unpublish": owner and answer.visibility in (PUBLIC, PENDING),
        "remove": viewer.admin and answer.visibility != REMOVED,
        "restore": viewer.admin and answer.visibility in (PENDING, REMOVED),
        "delete": viewer.admin or owner,
    }


def listed(answer: AnswerModel) -> bool:
    """Whether the answer belongs in public lists, sitemaps and search engines."""
    return answer.visibility == PUBLIC and answer.revision > 0


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def summary_view(answer: AnswerModel) -> dict:
    """An answer in a list: enough to show it and link to it."""
    return {
        "id": answer.id,
        "path": f"/answers/{answer.id}",
        "question": answer.question,
        "summary": answer.summary,
        "route": answer.route,
        "visibility": answer.visibility,
        "status": answer.status,
        "revision": answer.revision,
        "anonymous": answer.owner_id is None,
        "created_at": _iso(answer.created_at),
        "updated_at": _iso(answer.updated_at),
        "published_at": _iso(answer.published_at),
    }


def revision_view(rev: AnswerRevisionModel) -> dict:
    return {
        "n": rev.n,
        "body_md": rev.body_md,
        "charts": rev.charts or [],
        "verdicts": rev.verdicts or [],
        "gaps": rev.gaps or [],
        "grounding": rev.grounding or {},
        "instruction": rev.instruction,
        "requested_as": rev.requested_as,
        "model": rev.model,
        "created_at": _iso(rev.created_at),
    }


def history_entry(rev: AnswerRevisionModel) -> dict:
    """A revision in the answer's history: what asked for it, not its text."""
    return {"n": rev.n, "instruction": rev.instruction, "requested_as": rev.requested_as,
            "created_at": _iso(rev.created_at)}


def full_view(answer: AnswerModel, viewer: Viewer, current: AnswerRevisionModel | None,
              history: list[AnswerRevisionModel]) -> dict:
    """An answer on its own page."""
    out = summary_view(answer)
    out.update({
        "quote": answer.quote,
        "source_url": answer.source_url,
        "mine": viewer.owns(answer),
        "listed": listed(answer),
        "current": revision_view(current) if current is not None else None,
        "revisions": [history_entry(r) for r in history],
        "can": permissions(answer, viewer),
    })
    if viewer.admin or viewer.owns(answer):
        # Why it is held or was taken down: for the people who can act on it.
        out["check"] = {"verdict": answer.check_verdict, "reason": answer.check_reason,
                        "categories": answer.check_categories or []}
        out["removed_reason"] = answer.removed_reason
    return out


def _now() -> datetime:
    return datetime.now(timezone.utc)


class AnswerRepository:
    """Answers and their revisions, in Postgres."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, **fields) -> AnswerModel:
        row = AnswerModel(**fields)
        self._session.add(row)
        await self._session.flush()
        return row

    async def get(self, answer_id: str) -> AnswerModel | None:
        if not is_uuid(answer_id):
            return None
        return await self._session.get(AnswerModel, answer_id)

    async def add_revision(self, answer: AnswerModel, **fields) -> AnswerRevisionModel:
        """Write the next revision and make it the answer's current one."""
        rev = AnswerRevisionModel(answer_id=answer.id, n=answer.revision + 1, **fields)
        self._session.add(rev)
        answer.revision = rev.n
        answer.updated_at = _now()
        await self._session.flush()
        return rev

    async def revision(self, answer_id: str, n: int) -> AnswerRevisionModel | None:
        return await self._session.get(AnswerRevisionModel, (answer_id, n))

    async def revisions(self, answer_id: str) -> list[AnswerRevisionModel]:
        result = await self._session.execute(
            select(AnswerRevisionModel).where(AnswerRevisionModel.answer_id == answer_id)
            .order_by(AnswerRevisionModel.n))
        return list(result.scalars())

    async def owned(self, owner_id: str, limit: int,
                    before: datetime | None = None) -> list[AnswerModel]:
        query = select(AnswerModel).where(AnswerModel.owner_id == owner_id,
                                          AnswerModel.revision > 0)
        if before is not None:
            query = query.where(AnswerModel.updated_at < before)
        result = await self._session.execute(
            query.order_by(AnswerModel.updated_at.desc()).limit(min(limit, MAX_PAGE)))
        return list(result.scalars())

    async def with_visibility(self, visibility: str, limit: int,
                              before: datetime | None = None) -> list[AnswerModel]:
        """Answers in one visibility, newest first: the public list (by when
        they were published) or the held ones (by when they were asked)."""
        order = (AnswerModel.published_at if visibility == PUBLIC
                 else AnswerModel.created_at)
        query = select(AnswerModel).where(AnswerModel.visibility == visibility,
                                          AnswerModel.revision > 0)
        if before is not None:
            query = query.where(order < before)
        result = await self._session.execute(
            query.order_by(order.desc().nulls_last()).limit(min(limit, MAX_PAGE)))
        return list(result.scalars())

    async def public_index(self, limit: int = 10_000) -> list[tuple[str, datetime]]:
        """(id, last change) of every public answer, for the sitemap."""
        result = await self._session.execute(
            select(AnswerModel.id, AnswerModel.updated_at)
            .where(AnswerModel.visibility == PUBLIC, AnswerModel.revision > 0)
            .order_by(AnswerModel.published_at.desc().nulls_last()).limit(limit))
        return [(row[0], row[1]) for row in result.all()]

    async def delete(self, answer_id: str) -> None:
        await self._session.execute(delete(AnswerModel).where(AnswerModel.id == answer_id))
        await self._session.flush()

    async def touch(self, answer: AnswerModel) -> None:
        answer.updated_at = _now()
        await self._session.flush()

    async def commit(self) -> None:
        await self._session.commit()
