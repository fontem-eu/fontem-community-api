"""One verdict per listed claim, and the colour a page marks it in."""
# pylint: disable=missing-function-docstring
from __future__ import annotations

import pytest

from src.parliament_checks.verdicts import one_verdict, tone


def parts(*verdicts):
    return [{"claim": f"part {i}", "verdict": v, "summary": "s"} for i, v in enumerate(verdicts)]


@pytest.mark.parametrize("recorded, expected", [
    (parts("supported"), "supported"),
    (parts("not_supported", "not_supported"), "not_supported"),
    # Parts that went different ways: the claim as a whole is neither.
    (parts("supported", "not_supported"), "partly_supported"),
    # Part decided, part not: not confirmed as a whole.
    (parts("supported", "cant_check"), "partly_supported"),
    (parts("cant_check", "missing_context"), "missing_context"),
    # Words the check found to be no claim do not count against the rest.
    (parts("supported", "not_a_claim"), "supported"),
    (parts("not_a_claim"), "not_a_claim"),
    # A check that recorded nothing decided nothing.
    ([], "cant_check"),
])
def test_a_claim_gets_one_verdict_from_its_parts(recorded, expected):
    assert one_verdict(recorded) == expected


@pytest.mark.parametrize("verdict, colour", [
    ("supported", "true"), ("not_supported", "false"), ("partly_supported", "undecided"),
    ("missing_context", "undecided"), ("cant_check", "undecided"),
    ("out_of_scope", "undecided"), (None, "undecided"),
])
def test_only_supported_and_not_supported_are_coloured_true_or_false(verdict, colour):
    assert tone(verdict) == colour
