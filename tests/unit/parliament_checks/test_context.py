"""What a blind check is given: the passage a claim stands in, without who said it."""
# pylint: disable=missing-function-docstring
from __future__ import annotations

from src.parliament_checks.context import (
    REDACTED, context_of, for_the_check, locate, passage, redact,
)

SPEECH = ("Madam President, on behalf of the PPE Group, thank you.\n"
          "Unemployment in the EU fell to 5.9% last year. That is a record low.\n"
          "We must do more.")


def test_a_claim_is_given_the_paragraph_it_stands_in():
    assert passage(SPEECH, "fell to 5.9%") == (
        "Unemployment in the EU fell to 5.9% last year. That is a record low.")


def test_the_quote_is_found_whatever_its_spacing_quotation_marks_or_case():
    assert locate("It’s  6%  now", "it's 6% NOW") == (0, 13)
    assert locate("Prices rose.", "prices fell") is None
    assert passage(SPEECH, "nowhere in it") == ""


def test_a_long_paragraph_is_cut_to_the_sentences_around_the_claim():
    filler = " ".join(f"Sentence number {i} is here." for i in range(60))
    text = f"{filler} The deficit was 3.1% in 2025. {filler}"
    cut = passage(text, "deficit was 3.1%", limit=200)
    assert "The deficit was 3.1% in 2025." in cut
    assert 100 < len(cut) <= 200
    # Sentences on both sides, the claim in the middle.
    assert cut.startswith("Sentence number") and cut.endswith("is here.")
    before, after = cut.split("The deficit was 3.1% in 2025.")
    assert abs(len(before) - len(after)) < 40


def test_the_speakers_name_group_and_party_are_taken_out():
    names = ("Anna Example", "PPE", "Group of the European People's Party", "Independent")
    text = "Anna Example, for the PPE Group (ppe), as an independent expert said."
    assert redact(text, names) == f"{REDACTED}, for the {REDACTED} Group ({REDACTED}), " \
                                  "as an independent expert said."
    # A name inside a longer word is not a name.
    assert redact("the PPEX index", ("PPE",)) == "the PPEX index"


def test_the_passage_is_in_the_parliaments_english_where_the_speech_has_it():
    text = "Die Arbeitslosigkeit sank auf 5,9 %. Danke, Frau Präsidentin."
    text_en = "Unemployment fell to 5.9%. Thank you, Madam President."
    assert context_of(text, text_en, "sank auf 5,9 %", "fell to 5.9%", ()) == text_en
    # Where the English quote cannot be found, the words as said.
    assert context_of(text, text_en, "sank auf 5,9 %", "", ()) == text


def test_a_check_is_told_the_debates_subject_and_the_passage():
    told = for_the_check("Labour market in the EU", "Unemployment fell to 5.9%.")
    assert told == ("A debate of the European Parliament on: Labour market in the EU\n"
                    "The passage the text comes from: Unemployment fell to 5.9%.")
    assert for_the_check("", "") == ""


def test_the_group_they_speak_on_behalf_of_is_taken_out_too():
    text = ("Madam President, on behalf of the Greens/EFA Group, I say this. "
            "On behalf of my group: no. The PPE Group voted for it.")
    assert redact(text, ()) == (
        f"Madam President, on behalf of {REDACTED} Group, I say this. "
        "On behalf of my group: no. The PPE Group voted for it.")
