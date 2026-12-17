"""The European Parliament's speeches, fact-checked: what the pages read.

The checks are made by a job (src/parliament_checks); these only read them,
for anyone, signed in or not. A debate page marks each claim's words in its
speeches; a politician's page counts their checked claims by verdict and lists
them.
"""
from __future__ import annotations

from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Path, Query

from src.parliament_checks.store import ParliamentChecks
from src.parliament_checks.views import claim_view, counts_view, person_claim_view

router = APIRouter(prefix="/parliament", tags=["parliament checks"])

#: fontem-api's ids: "MTG-PL-2026-12-15-PVCRE-ITM-20" for a debate, digits for a person.
DebateId = Annotated[str, Query(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9._-]+$")]
PersonId = Annotated[str, Path(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9._-]+$")]


@router.get("/checks")
@inject
async def debate_checks(debate_id: DebateId, *,
                        store: FromDishka[ParliamentChecks]) -> dict:
    """The claims checked in a debate's speeches, speech by speech, with the
    words to mark and their verdict. Claims outside Dargle's data are listed
    too, as out_of_scope: they were not checked."""
    return {"results": [claim_view(row) for row in await store.for_debate(debate_id)]}


@router.get("/politicians/{person_id}/checks")
@inject
async def politician_checks(
    person_id: PersonId,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    *,
    store: FromDishka[ParliamentChecks],
) -> dict:
    """A politician's checked claims, the newest first, and how many the data
    supported (true), contradicted (false) or could not decide (undecided)."""
    rows = await store.for_person(person_id, limit + 1, offset)
    return {"counts": counts_view(await store.verdicts_of(person_id)),
            "has_more": len(rows) > limit,
            "results": [person_claim_view(row) for row in rows[:limit]]}
