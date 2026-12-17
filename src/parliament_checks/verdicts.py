"""One verdict per claim, and the colour a page marks it in.

A fact check is asked about one listed claim, but its agent may record that
claim in parts (src/ask/harness.py: at most five per text). The listed claim
gets one verdict from them: theirs when they agree; partly supported when parts
went different ways or only some could be decided, since the claim as a whole
is then neither confirmed nor contradicted.

The page shows three colours (owner, 2026-12-17): green where the data
supports the words, red where it does not, and grey where Dargle cannot be
decisive: partly supported, missing context, can't check, and the claims its
data could not settle at all, which were never checked (`OUT_OF_SCOPE`).
"""
from __future__ import annotations

SUPPORTED = "supported"
NOT_SUPPORTED = "not_supported"
PARTLY = "partly_supported"
MISSING_CONTEXT = "missing_context"
CANT_CHECK = "cant_check"
NOT_A_CLAIM = "not_a_claim"
#: Not a verdict the agent gives: a listed claim outside Dargle's data, not checked.
OUT_OF_SCOPE = "out_of_scope"

#: The page's three colours.
TRUE, FALSE, UNDECIDED = "true", "false", "undecided"

_DECIDED = {SUPPORTED, NOT_SUPPORTED, PARTLY}


def one_verdict(recorded: list[dict]) -> str:
    """The listed claim's verdict from the parts its check recorded."""
    verdicts = {str(c.get("verdict") or CANT_CHECK) for c in recorded if isinstance(c, dict)}
    verdicts.discard(NOT_A_CLAIM)
    if not verdicts:
        return NOT_A_CLAIM if recorded else CANT_CHECK
    if len(verdicts) == 1:
        return verdicts.pop()
    if verdicts & _DECIDED:
        return PARTLY
    return MISSING_CONTEXT if MISSING_CONTEXT in verdicts else CANT_CHECK


def tone(verdict: str | None) -> str:
    """The colour a verdict is marked in: true, false or undecided."""
    if verdict == SUPPORTED:
        return TRUE
    if verdict == NOT_SUPPORTED:
        return FALSE
    return UNDECIDED
