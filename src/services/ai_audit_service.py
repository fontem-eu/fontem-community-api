"""Reading the AI audit record, for administrators only.

What everyone asked the assistant and what it said, so it has an action of its
own, `admin:ai_audit`: admin only, email confirmed, and, like every require(),
written to the authorisation audit log whether allowed or refused. Who has read
other people's questions is itself worth being able to answer.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from src.assistant.audit_log import STATUSES, SURFACES
from src.domain.ai_audit import (
    MAX_PAGE_SIZE, SUMMARY_MAX_DAYS, AiAuditCursor, AiAuditFilter, AiInteraction,
)
from src.repositories.ai_audit_repository import AiAuditRepository
from src.services.authz import Action, AuthorizationService
from src.services.exceptions import InvalidInput, NotFound

ASKERS = ("user", "visitor")
#: Longest text a search may look for: it is a substring scan over the questions.
MAX_SEARCH_CHARS = 200


class AiAuditService:
    def __init__(self, repo: AiAuditRepository, authz: AuthorizationService) -> None:
        self._repo = repo
        self._authz = authz

    async def _admit(self, admin_id: str) -> None:
        # Authorisation first: one who may not read the record is refused
        # before their arguments are judged.
        principal = await self._authz.principal(admin_id)
        await self._authz.require(principal, Action.ADMIN_AI_AUDIT)

    async def summary(self, admin_id: str, *, days: int = 30) -> dict:
        await self._admit(admin_id)
        if not 1 <= days <= SUMMARY_MAX_DAYS:
            raise InvalidInput(f"days must be between 1 and {SUMMARY_MAX_DAYS}")
        today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        since = today - timedelta(days=days - 1)
        return {"since": since.date().isoformat(), "days": days,
                **await self._repo.summary(since=since)}

    # One keyword argument per filter the list offers.
    # pylint: disable-next=too-many-arguments
    async def page(self, admin_id: str, *, flt: AiAuditFilter, before: str | None = None,
                   limit: int = 50) -> tuple[list[AiInteraction], str | None]:
        """A page, newest first, and the cursor of the next one (None at the end)."""
        await self._admit(admin_id)
        for value, allowed, name in ((flt.surface, SURFACES, "surface"),
                                     (flt.asker, ASKERS, "asker"),
                                     (flt.status, STATUSES, "status")):
            if value is not None and value not in allowed:
                raise InvalidInput(f"{name} must be one of: {', '.join(allowed)}")
        if flt.user_id is not None and not _is_uuid(flt.user_id):
            raise InvalidInput("user_id must be a user's id")
        if flt.text is not None and len(flt.text) > MAX_SEARCH_CHARS:
            raise InvalidInput(f"search text is limited to {MAX_SEARCH_CHARS} characters")
        if not 1 <= limit <= MAX_PAGE_SIZE:
            raise InvalidInput(f"limit must be between 1 and {MAX_PAGE_SIZE}")
        cursor = None
        if before:
            cursor = AiAuditCursor.decode(before)
            if cursor is None:
                raise InvalidInput("before is not a cursor from this list")
        rows = await self._repo.page(flt, before=cursor, limit=limit + 1)
        more = len(rows) > limit
        rows = rows[:limit]
        nxt = AiAuditCursor(rows[-1].created_at, rows[-1].id).encode() if more else None
        return rows, nxt

    async def get(self, admin_id: str, interaction_id: str) -> AiInteraction:
        await self._admit(admin_id)
        found = await self._repo.get(interaction_id) if _is_uuid(interaction_id) else None
        if found is None:
            raise NotFound("No such interaction.")
        return found


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True
