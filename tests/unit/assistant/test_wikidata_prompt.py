"""The base prompt tells the model what a `wikidata` block is and how to
use it. investigate_entity carries the block; without these sentences a
model has no reason to keep Wikidata's facts apart from Dargle's own."""
from src.api.di import _DEFAULT_SYSTEM_PROMPT


def _grounding() -> str:
    start = _DEFAULT_SYSTEM_PROMPT.index("## Grounding")
    return _DEFAULT_SYSTEM_PROMPT[start:_DEFAULT_SYSTEM_PROMPT.index("## Answering")]


def test_the_grounding_rules_name_the_wikidata_block():
    assert "`wikidata` block" in _grounding()


def test_it_is_attributed_linked_and_never_a_source_of_figures():
    text = " ".join(_grounding().split())
    assert "not Dargle's data" in text
    assert 'Attribute what you take from it ("according to Wikidata")' in text
    assert "give its `url`" in text
    assert "never take a figure from it" in text
