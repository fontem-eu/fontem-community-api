"""HTML from the model, as the TipTap blocks the story editor stores.

`replace_body` speaks HTML. While every edit was a card, the browser turned
that HTML into a document: the editor's own `setContent` parsed it. An edit
the server saves itself has no editor to parse it, so this does the same
job here, for the subset the story editor understands: paragraphs, headings,
lists, quotes, code, rules and line breaks, with bold, italic, underline,
strike, inline code and links.

Anything else keeps its text and loses its tag. The input is sanitised with
the same allow-list the editor's own saves go through first, so nothing this
returns can carry markup the platform would refuse from a person.
"""
from __future__ import annotations

import re
from html.parser import HTMLParser

from src.services.sanitize import sanitize_html

#: Inline tags and the TipTap mark each one becomes.
_MARKS = {
    "strong": "bold", "b": "bold",
    "em": "italic", "i": "italic",
    "u": "underline",
    "s": "strike", "del": "strike",
    "code": "code",
}

_SPACES = re.compile(r"\s+")

# The TipTap node names this builds, named once.
PARAGRAPH = "paragraph"
HEADING = "heading"
CODE_BLOCK = "codeBlock"
CONTENT = "content"
TEXT = "text"
#: Blocks that hold text directly.
_TEXTBLOCKS = (PARAGRAPH, HEADING, CODE_BLOCK)
#: Blocks that hold other blocks, and are dropped when left empty.
_EMPTIABLE = ("bulletList", "orderedList", "listItem", "blockquote")

_HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}

#: Block containers whose children are blocks, not text.
_CONTAINERS = {"ul": "bulletList", "ol": "orderedList",
               "li": "listItem", "blockquote": "blockquote"}


class _Builder(HTMLParser):
    """A stack of open blocks; text lands in the innermost textblock."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root: dict = {"type": "doc", CONTENT: []}
        self._stack: list[dict] = [self.root]
        self._marks: list[dict] = []
        self._pre = 0

    # ── structure ──────────────────────────────────────────────
    def _top(self) -> dict:
        return self._stack[-1]

    def _push(self, node: dict) -> None:
        self._top().setdefault(CONTENT, []).append(node)
        self._stack.append(node)

    def _pop_to(self, node_type: str) -> None:
        """Close blocks up to and including the innermost `node_type`."""
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i]["type"] == node_type:
                del self._stack[i:]
                return

    def _textblock(self) -> dict:
        """The block text goes into, opening a paragraph where needed.

        Text straight inside a list item or a quote is wrapped in a
        paragraph, as TipTap requires; text at the top level likewise.
        """
        top = self._top()
        if top["type"] in _TEXTBLOCKS:
            return top
        para = {"type": PARAGRAPH, CONTENT: []}
        self._push(para)
        return para

    def _close_textblock(self) -> None:
        if self._top()["type"] in _TEXTBLOCKS:
            self._stack.pop()

    # ── parser callbacks ───────────────────────────────────────
    def handle_starttag(self, tag: str, attrs) -> None:
        attrs = dict(attrs)
        if tag in _MARKS:
            self._marks.append({"type": _MARKS[tag]})
        elif tag == "a":
            href = attrs.get("href") or ""
            self._marks.append({"type": "link", "attrs": {"href": href}}
                               if href else {"type": "_none"})
        elif tag == "p":
            self._close_textblock()
            self._push({"type": PARAGRAPH, CONTENT: []})
        elif tag in _HEADINGS:
            self._close_textblock()
            self._push({"type": HEADING, "attrs": {"level": _HEADINGS[tag]},
                        CONTENT: []})
        elif tag == "pre":
            self._close_textblock()
            self._pre += 1
            self._push({"type": CODE_BLOCK, CONTENT: []})
        elif tag in _CONTAINERS:
            self._close_textblock()
            self._push({"type": _CONTAINERS[tag], CONTENT: []})
        elif tag == "br":
            self._textblock()[CONTENT].append({"type": "hardBreak"})
        elif tag == "hr":
            self._close_textblock()
            self._top().setdefault(CONTENT, []).append({"type": "horizontalRule"})

    def handle_endtag(self, tag: str) -> None:
        if tag in _MARKS or tag == "a":
            if self._marks:
                self._marks.pop()
        elif tag in ("p", *_HEADINGS):
            self._close_textblock()
        elif tag == "pre":
            self._pre = max(0, self._pre - 1)
            self._pop_to(CODE_BLOCK)
        elif tag in _CONTAINERS:
            self._close_textblock()
            self._pop_to(_CONTAINERS[tag])

    def handle_data(self, data: str) -> None:
        if not self._pre:
            # HTML whitespace: a run collapses to one space, which is kept --
            # it is what separates "are" from a bold "a quarter". Whitespace
            # alone between two blocks is layout, not text.
            data = _SPACES.sub(" ", data)
            if data == " " and self._top()["type"] not in (PARAGRAPH, HEADING):
                return
        node: dict = {"type": TEXT, TEXT: data}
        marks = [m for m in self._marks if m["type"] != "_none"]
        if marks and self._top()["type"] != CODE_BLOCK:
            node["marks"] = [dict(m) for m in marks]
        self._textblock()[CONTENT].append(node)


def _trimmed(children: list[dict]) -> list[dict]:
    """A textblock's children without the whitespace at its two edges."""
    if children and children[0].get("type") == TEXT:
        children[0][TEXT] = children[0][TEXT].lstrip()
    if children and children[-1].get("type") == TEXT:
        children[-1][TEXT] = children[-1][TEXT].rstrip()
    return [c for c in children if c.get("type") != TEXT or c[TEXT]]


def _tidy(node: dict) -> dict | None:
    """Drop empty textblocks and containers, and trim each textblock."""
    kind = node.get("type")
    if kind == TEXT:
        return node if node.get(TEXT) else None
    children = [c for c in (_tidy(c) for c in node.get(CONTENT) or []) if c]
    if kind in (PARAGRAPH, HEADING):
        children = _trimmed(children)
    if not children and kind in (PARAGRAPH, HEADING, *_EMPTIABLE):
        return None
    if CONTENT in node or children:
        node = {**node, CONTENT: children}
    return node


def blocks_from_html(html: str) -> list[dict]:
    """The top-level TipTap blocks for `html`. Plain text is one paragraph
    per blank-line-separated chunk, which is what a model that forgot the
    tags meant."""
    if "<" not in (html or ""):
        return [{"type": PARAGRAPH, CONTENT: [{"type": TEXT, TEXT: chunk.strip()}]}
                for chunk in (html or "").split("\n\n") if chunk.strip()]
    builder = _Builder()
    builder.feed(sanitize_html(html))
    builder.close()
    return [b for b in (_tidy(b) for b in builder.root[CONTENT]) if b]
