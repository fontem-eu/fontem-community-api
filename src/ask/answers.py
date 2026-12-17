"""Structured answers: who may see one, who may do what to it, and where
they are kept.

An answer is written by the assistant alone (AnswerModel, AnswerRevisionModel).
People act on it, never in it. Every answer starts private, and goes public only
when whoever asked says so:

==============  ===============================  ==============================
                a signed-in user's answer        a visitor's answer (no owner)
==============  ===============================  ==============================
owner           the account                      the browser holding its key
read            owner; administrators (see       owner; administrators; anyone
                below); anyone once public       once public
publish         owner (the question is checked)  owner (the question is checked)
unpublish       owner                            owner
revise          owner; an administrator once     owner; an administrator
                public
remove/restore  an administrator                 an administrator
delete          owner; an administrator once     owner; an administrator
                public
==============  ===============================  ==============================

Administrators can read a signed-in user's private answer: the platform answers
for what its assistant says, and the privacy policy says they read it
(src/assistant/audit_log.py keeps the same record of every turn). Not one written
before the policy said so (`reviewable` false, migration 042): that one was
written under the promise that they could not, and to them it does not exist.
Reading is all they may do with a signed-in user's private answer: revising or
deleting it stays its owner's. Once its owner asks for it to go public it is
"pending" (held for them by the question check, listed nowhere), then "public",
or "removed" (taken down by them: its owner and the administrators can still
read it, nobody else).

A visitor's key is a random string their browser made and keeps; only its hash is
stored. Signing in claims their answers for the account (`claim`), after which
they are like any signed-in user's. Administrators can read visitors' answers
because there is no account to protect and no other way to see what is asked.
"""
from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.ask.harness import VERDICTS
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


#: What a visitor key may look like: long and random, of the browser's making.
_VISITOR_KEY = re.compile(r"[A-Za-z0-9_-]{32,128}")


def visitor_hash(key: str | None) -> str | None:
    """A visitor's key as it is kept; None for no key, or nothing like one."""
    if not key or not _VISITOR_KEY.fullmatch(key):
        return None
    return hashlib.sha256(key.encode()).hexdigest()


@dataclass(frozen=True)
class Viewer:
    """Who is asking: a user id (None for a visitor), whether they are an
    administrator of answers, and the hash of any visitor key they hold."""
    user_id: str | None = None
    admin: bool = False
    visitor: str | None = None

    def owns(self, answer: AnswerModel) -> bool:
        if answer.owner_id is not None:
            return self.user_id == answer.owner_id
        return self.visitor is not None and self.visitor == answer.visitor_key_hash


def can_view(answer: AnswerModel, viewer: Viewer) -> bool:
    if viewer.owns(answer) or answer.visibility == PUBLIC:
        return True
    if not viewer.admin:
        return False
    # Can_view is what every other right rests on, so an answer from before the
    # policy stays out of reach until its owner puts it forward.
    return (answer.owner_id is None or answer.reviewable
            or answer.visibility in (PENDING, REMOVED))


def _admin_acts(answer: AnswerModel, viewer: Viewer) -> bool:
    """Whether an administrator may act on this answer: a visitor's, or one its
    owner has put forward. A signed-in user's private answer they may only read."""
    return viewer.admin and (answer.owner_id is None or answer.visibility != PRIVATE)


def permissions(answer: AnswerModel, viewer: Viewer) -> dict[str, bool]:
    """What this viewer may do to this answer, for the page's buttons and the
    endpoints' checks alike."""
    owner = viewer.owns(answer)
    return {
        "revise": _admin_acts(answer, viewer) or (owner and answer.visibility != REMOVED),
        "publish": owner and answer.visibility == PRIVATE,
        "unpublish": owner and answer.visibility in (PUBLIC, PENDING),
        "remove": viewer.admin and answer.visibility in (PUBLIC, PENDING),
        "restore": viewer.admin and answer.visibility in (PENDING, REMOVED),
        "delete": _admin_acts(answer, viewer) or owner,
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


def claims_view(rows: list | None) -> list[dict]:
    """A revision's recorded claims as they are served: the claim, its verdict
    and what the data shows. Answers kept between 2026-11-17 and 2026-12-15 have
    no verdict, and are served without one."""
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        claim = {"claim": str(r.get("claim") or ""), "summary": str(r.get("summary") or "")}
        if r.get("verdict") in VERDICTS:
            claim["verdict"] = r["verdict"]
        out.append(claim)
    return out


def revision_view(rev: AnswerRevisionModel) -> dict:
    return {
        "n": rev.n,
        "body_md": rev.body_md,
        "charts": rev.charts or [],
        "verdicts": claims_view(rev.verdicts),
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

    async def of_visitor(self, key_hash: str, limit: int,
                         before: datetime | None = None) -> list[AnswerModel]:
        query = select(AnswerModel).where(AnswerModel.visitor_key_hash == key_hash,
                                          AnswerModel.owner_id.is_(None),
                                          AnswerModel.revision > 0)
        if before is not None:
            query = query.where(AnswerModel.updated_at < before)
        result = await self._session.execute(
            query.order_by(AnswerModel.updated_at.desc()).limit(min(limit, MAX_PAGE)))
        return list(result.scalars())

    async def anonymous(self, limit: int, before: datetime | None = None) -> list[AnswerModel]:
        """Visitors' answers, whatever their visibility, newest first."""
        query = select(AnswerModel).where(AnswerModel.owner_id.is_(None),
                                          AnswerModel.revision > 0)
        if before is not None:
            query = query.where(AnswerModel.created_at < before)
        result = await self._session.execute(
            query.order_by(AnswerModel.created_at.desc()).limit(min(limit, MAX_PAGE)))
        return list(result.scalars())

    async def claim(self, key_hash: str, owner_id: str) -> int:
        """A visitor signed in: their answers become their account's."""
        result = await self._session.execute(
            update(AnswerModel)
            .where(AnswerModel.visitor_key_hash == key_hash, AnswerModel.owner_id.is_(None))
            .values(owner_id=owner_id, visitor_key_hash=None))
        await self._session.flush()
        return result.rowcount or 0

    async def with_visibility(self, visibility: str, limit: int,
                              before: datetime | None = None,
                              exclude_owner: str | None = None) -> list[AnswerModel]:
        """Answers in one visibility, newest first: the public list (by when
        they were published) or the held ones (by when they were asked).
        `exclude_owner` leaves one account's answers out."""
        order = (AnswerModel.published_at if visibility == PUBLIC
                 else AnswerModel.created_at)
        query = select(AnswerModel).where(AnswerModel.visibility == visibility,
                                          AnswerModel.revision > 0)
        if exclude_owner is not None:
            query = query.where(AnswerModel.owner_id.is_distinct_from(exclude_owner))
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
