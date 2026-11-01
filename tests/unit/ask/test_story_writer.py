"""An answer written down as a draft data story (src/ask/story_writer.py)."""
from __future__ import annotations

from src.ask.story_writer import (
    abstract_of, inline, markdown_blocks, recipe_from_spec, story_document,
)

SPEC = {"sources": [{"name": "s1", "lang": "cypher", "query": "RETURN 1 AS v"}],
        "chart": "bar_h", "x": "label", "y": "v"}


def types(blocks):
    return [b["type"] for b in blocks]


class TestRecipe:
    def test_a_plot_becomes_the_editors_widget_recipe(self):
        recipe = recipe_from_spec("By year", SPEC)
        assert recipe["data_params"] == {"sources": SPEC["sources"], "transform": ""}
        assert recipe["ui_params"]["chart"] == "bar_h"
        assert (recipe["ui_params"]["x"], recipe["ui_params"]["y"]) == ("label", "v")

    def test_a_plot_that_cannot_rerun_is_not_one(self):
        assert recipe_from_spec("x", {**SPEC, "chart": None}) is None
        assert recipe_from_spec("x", {**SPEC, "sources": []}) is None


class TestMarkdown:
    def test_the_shapes_an_answer_uses(self):
        md = ("## Answer\n\nIt is **1,234** contracts, see [TED](https://ted.europa.eu/x).\n\n"
              "- one\n- two\n\n1. first\n2. second\n\n> quoted\n\n"
              "| Year | Count |\n|---|---|\n| 2024 | 12 |\n\n---\n")
        blocks = markdown_blocks(md)
        assert types(blocks) == ["heading", "paragraph", "bulletList", "orderedList",
                                 "blockquote", "table", "horizontalRule"]
        table = blocks[5]
        assert table["content"][0]["content"][0]["type"] == "tableHeader"
        assert table["content"][1]["content"][0]["content"][0]["content"][0]["text"] == "2024"

    def test_marks(self):
        nodes = inline("a **b** *c* `d` [e](/company/1) [f](javascript:alert(1))")
        marked = {n["text"]: n.get("marks", [{}])[0].get("type") for n in nodes}
        assert marked["b"] == "bold" and marked["c"] == "italic" and marked["d"] == "code"
        assert marked["e"] == "link"
        assert marked["f"] is None  # an unsafe link keeps its words, loses its target

    def test_a_marker_places_the_chart_and_an_unplaced_one_is_appended(self):
        first, second = recipe_from_spec("By year", SPEC), recipe_from_spec("By buyer", SPEC)
        blocks = markdown_blocks("Text.\n\n[[chart: By buyer]]\n\nMore.", [first, second])
        assert types(blocks) == ["paragraph", "widget", "paragraph", "widget"]
        assert blocks[1]["attrs"]["title"] == "By buyer"
        assert blocks[3]["attrs"]["title"] == "By year"
        assert blocks[1]["attrs"]["widget_type"] == "pipeline"

    def test_a_marker_with_no_chart_is_dropped(self):
        assert types(markdown_blocks("[[chart: nothing]]\n\nText.")) == ["paragraph"]


def test_the_story_opens_with_what_was_asked():
    doc = story_document("Is it true?", "No.", [], quote="Hungary got €22bn",
                         footnote="Drafted by the Dargle assistant.")
    assert doc["version"] == 2
    content = doc["tiptap"]["content"]
    assert types(content) == ["blockquote", "paragraph", "paragraph", "paragraph"]
    assert content[1]["content"][0]["text"] == "Is it true?"


def test_the_abstract_is_the_first_prose():
    answer = "## Short answer\n\n**About 1,234** contracts went to [them](/x).\n\n- detail"
    assert abstract_of(answer) == "About 1,234 contracts went to them."
