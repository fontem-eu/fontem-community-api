"""The checks as the pages get them (src/api/routers/parliament_checks.py).

A claim comes with the words to mark in the speech, as said (`quote`) and in
the Parliament's English (`quote_en`), its verdict and the colour that goes
with it (`tone`: true, false or undecided), the sentence that sets the claim
beside the data, and its answer page when that is public.
"""
from __future__ import annotations

from src.infra.postgres.models import ParliamentClaimModel
from src.parliament_checks.verdicts import FALSE, OUT_OF_SCOPE, TRUE, UNDECIDED, tone


def claim_view(row: ParliamentClaimModel) -> dict:
    """One claim of a speech, as a debate page marks it."""
    verdict = row.verdict if row.status == "checked" else OUT_OF_SCOPE
    return {
        "speech_id": row.speech_id,
        "quote": row.quote,
        "quote_en": row.quote_en,
        "claim": row.claim,
        "verdict": verdict,
        "tone": tone(verdict),
        "summary": row.summary,
        # A page held by the question check is not linked to.
        "answer_id": row.answer_id if row.published else None,
    }


def person_claim_view(row: ParliamentClaimModel) -> dict:
    """One of a speaker's checked claims, with where it was said."""
    return {**claim_view(row), "debate_id": row.debate_id,
            "date": row.sitting_date.isoformat()}


def counts_view(verdicts: dict[str, int]) -> dict:
    """A speaker's checked claims by colour, and in all."""
    out = {TRUE: 0, FALSE: 0, UNDECIDED: 0}
    for verdict, n in verdicts.items():
        out[tone(verdict)] += n
    return {**out, "checked": sum(out.values())}
