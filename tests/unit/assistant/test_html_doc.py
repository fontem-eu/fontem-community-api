"""HTML from the model becomes the blocks the story editor stores.

A saved replace_body has no browser editor to parse its HTML, so the server
does: these pin the subset the story editor renders, and that nothing outside
the sanitiser's allow-list survives.
"""
# pylint: disable=missing-function-docstring
from src.assistant.html_doc import blocks_from_html


def _text(block):
    return "".join(c.get("text", "") for c in block.get("content", []))


def test_headings_paragraphs_and_lists():
    blocks = blocks_from_html(
        "<h2>Title</h2>\n<p>First.</p>\n<ol><li>One</li><li><p>Two</p></li></ol>"
        "<blockquote><p>Quoted.</p></blockquote><hr>")
    assert [b["type"] for b in blocks] == [
        "heading", "paragraph", "orderedList", "blockquote", "horizontalRule"]
    assert blocks[0]["attrs"] == {"level": 2}
    items = blocks[2]["content"]
    assert [i["type"] for i in items] == ["listItem", "listItem"]
    # Text straight in a list item is wrapped in a paragraph, as TipTap needs.
    assert [_text(i["content"][0]) for i in items] == ["One", "Two"]


def test_marks_and_links():
    [para] = blocks_from_html(
        '<p>A <strong>bold</strong> <em>claim</em>, <a href="https://ec.europa.eu">'
        "sourced</a>.</p>")
    texts = para["content"]
    assert texts[1] == {"type": "text", "text": "bold", "marks": [{"type": "bold"}]}
    assert texts[3]["marks"] == [{"type": "italic"}]
    assert texts[5]["marks"][0]["type"] == "link"
    assert texts[5]["marks"][0]["attrs"]["href"] == "https://ec.europa.eu"


def test_scripts_and_handlers_do_not_survive():
    blocks = blocks_from_html(
        '<p onclick="x()">Hi<script>alert(1)</script></p>'
        '<a href="javascript:alert(1)">bad</a>')
    flat = str(blocks)
    assert "alert" not in flat and "onclick" not in flat and "javascript" not in flat


def test_a_chart_marker_stays_a_paragraph_of_its_own():
    blocks = blocks_from_html("<p>Before.</p><p>[[chart: Poverty by country]]</p>")
    assert _text(blocks[1]) == "[[chart: Poverty by country]]"


def test_plain_text_is_split_on_blank_lines():
    blocks = blocks_from_html("First paragraph.\n\nSecond one.")
    assert [_text(b) for b in blocks] == ["First paragraph.", "Second one."]


def test_line_breaks_between_tags_are_not_text():
    blocks = blocks_from_html("<p>\n  One\n  line.\n</p>\n\n<p>Two</p>")
    assert [_text(b) for b in blocks] == ["One line.", "Two"]
