"""The comparison stories are scored by, which fontem-api shares.

``tests/fixtures/search_quality.json`` is the same file in both repositories:
a change to src/search/text.py that moves a case has to be made in both, or
stories and entities stop being on one scale.
"""
import json
from pathlib import Path

import pytest

from src.search.text import has_every_word, quality

CASES = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "search_quality.json").read_text("utf-8"))


@pytest.mark.parametrize("query,text,expected", CASES)
def test_quality_is_the_one_both_services_agree_on(query, text, expected):
    assert quality(query, text) == pytest.approx(expected, abs=0.002)


def test_every_word_in_any_form_and_order():
    assert has_every_word("lisboa águas", "Água em Lisboa")
    assert not has_every_word("lisboa porto", "Água em Lisboa")
