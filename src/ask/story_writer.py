"""An answer, written down as a draft data story.

The assistant answers in markdown, and the charts it made live in the Studio.
A data story is TipTap JSON with charts embedded as `pipeline` widgets, the
same nodes the editor's "Insert Studio plot" produces. This turns one into the
other, server-side, so an answered question can become a story the user opens,
edits and publishes like any other.

The markdown handled is what answers contain: headings, paragraphs, bullet
and numbered lists, block quotes, simple tables, rules, code, and the inline
marks bold, italic, code and links. Chart markers ("[[chart: name]]") on a
line of their own become the widget for the plot of that name. A plot the
answer never placed is added at the end rather than dropped.
"""
from __future__ import annotations

import re

from src.assistant.doc_edit import MARKER_RE

_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET = re.compile(r"^\s*[-*+]\s+(.*)$")
_ORDERED = re.compile(r"^\s*\d+[.)]\s+(.*)$")
_QUOTE = re.compile(r"^\s*>\s?(.*)$")
_RULE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
_TABLE_ROW = re.compile(r"^\s*\|(.*)\|\s*$")
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_INLINE = re.compile(
    r"(\*\*(?P<bold>.+?)\*\*)"
    r"|(`(?P<code>[^`]+)`)"
    r"|(\[(?P<label>[^\]]+)\]\((?P<href>[^)\s]+)\))"
    r"|((?<![\w*])\*(?P<em>[^*\s][^*]*?)\*(?![\w*]))"
    r"|((?<![\w_])_(?P<em2>[^_\s][^_]*?)_(?![\w_]))")
_SAFE_HREF = re.compile(r"^(https?://|mailto:|/(?!/))", re.IGNORECASE)


def recipe_from_spec(name: str, spec: dict) -> dict | None:
    """A Studio plot's spec as the widget the editor embeds, or None when the
    plot cannot re-run (no chart, or no sources). Mirrors
    StudioOps.plot_recipe, which reads the spec from the database first."""
    chart = (spec or {}).get("chart")
    sources = list((spec or {}).get("sources") or [])
    if not chart or not sources:
        return None
    ui = {"chart": chart, "x": spec.get("x", ""), "y": spec.get("y", ""),
          "y2": spec.get("y2", ""), "level": spec.get("level", 0),
          "bivariate": spec.get("bivariate", "none"),
          "series": list(spec.get("series") or []),
          "corrCols": list(spec.get("corrCols") or [])}
    if spec.get("events"):
        ui["events"] = spec["events"]
    return {"name": name or "Chart",
            "data_params": {"sources": sources, "transform": spec.get("transform", "")},
            "ui_params": ui}


def widget(recipe: dict) -> dict:
    """The TipTap node for one chart."""
    return {"type": "widget", "attrs": {
        "widget_type": "pipeline", "schema_version": 1, "title": recipe["name"],
        "data_params": recipe["data_params"], "ui_params": recipe["ui_params"]}}


def _text(value: str, marks: list[dict] | None = None) -> dict:
    node: dict = {"type": "text", "text": value}
    if marks:
        node["marks"] = marks
    return node


def inline(text: str) -> list[dict]:
    """Text nodes with marks for one line of markdown."""
    out: list[dict] = []
    pos = 0
    for match in _INLINE.finditer(text):
        if match.start() > pos:
            out.append(_text(text[pos:match.start()]))
        if match.group("bold") is not None:
            out.append(_text(match.group("bold"), [{"type": "bold"}]))
        elif match.group("code") is not None:
            out.append(_text(match.group("code"), [{"type": "code"}]))
        elif match.group("label") is not None:
            href = match.group("href")
            if _SAFE_HREF.match(href):
                out.append(_text(match.group("label"),
                                 [{"type": "link", "attrs": {"href": href}}]))
            else:
                out.append(_text(match.group("label")))
        else:
            out.append(_text(match.group("em") or match.group("em2"), [{"type": "italic"}]))
        pos = match.end()
    if pos < len(text):
        out.append(_text(text[pos:]))
    return [n for n in out if n["text"]]


def _paragraph(text: str) -> dict:
    content = inline(text)
    return {"type": "paragraph", "content": content} if content else {"type": "paragraph"}


def _cells(row: str) -> list[str]:
    return [c.strip() for c in _TABLE_ROW.match(row).group(1).split("|")]


def _table(rows: list[str]) -> dict:
    header, body = _cells(rows[0]), [_cells(r) for r in rows[2:]]
    width = len(header)

    def row(cells: list[str], kind: str) -> dict:
        cells = (cells + [""] * width)[:width]
        return {"type": "tableRow", "content": [
            {"type": kind, "content": [_paragraph(c)]} for c in cells]}

    return {"type": "table", "content": [row(header, "tableHeader")]
            + [row(r, "tableCell") for r in body]}


class _Plots:
    """The turn's charts, handed out by name, each at most once."""

    def __init__(self, recipes: list[dict]) -> None:
        self._recipes = list(recipes)
        self._used: set[int] = set()

    def take(self, number: str | None, label: str | None) -> dict | None:
        wanted = (label or "").strip().lower()
        for i, recipe in enumerate(self._recipes):
            if i not in self._used and wanted and recipe["name"].strip().lower() == wanted:
                self._used.add(i)
                return recipe
        if number and number.isdigit():
            i = int(number) - 1
            if 0 <= i < len(self._recipes) and i not in self._used:
                self._used.add(i)
                return self._recipes[i]
        for i, recipe in enumerate(self._recipes):
            if i not in self._used:
                self._used.add(i)
                return recipe
        return None

    def rest(self) -> list[dict]:
        return [r for i, r in enumerate(self._recipes) if i not in self._used]


class _Reader:
    """Markdown lines to TipTap blocks, one construct at a time.

    Each `_read_*` method looks at the line under the cursor and, when it is
    the start of its construct, consumes the whole construct and returns
    True. Paragraph text accumulates until a blank line or another
    construct ends it.
    """

    def __init__(self, markdown: str, recipes: list[dict]) -> None:
        self.lines = markdown.replace("\r\n", "\n").split("\n")
        self.i = 0
        self.blocks: list[dict] = []
        self.plots = _Plots(recipes)
        self._paragraph: list[str] = []

    def read(self) -> list[dict]:
        readers = (self._read_blank, self._read_marker, self._read_code, self._read_heading,
                   self._read_rule, self._read_table, self._read_quote, self._read_list)
        while self.i < len(self.lines):
            if not any(read() for read in readers):
                self._paragraph.append(self.lines[self.i].strip())
                self.i += 1
        self._flush()
        self.blocks.extend(widget(r) for r in self.plots.rest())
        return self.blocks

    @property
    def _line(self) -> str:
        return self.lines[self.i]

    def _flush(self) -> None:
        if self._paragraph:
            self.blocks.append(_paragraph(" ".join(self._paragraph)))
            self._paragraph.clear()

    def _emit(self, block: dict | None, advance: int = 1) -> bool:
        self._flush()
        if block is not None:
            self.blocks.append(block)
        self.i += advance
        return True

    def _read_blank(self) -> bool:
        return self._emit(None) if not self._line.strip() else False

    def _read_marker(self) -> bool:
        marker = MARKER_RE.fullmatch(self._line.strip())
        if not marker:
            return False
        recipe = self.plots.take(marker.group(1), marker.group(2))
        return self._emit(widget(recipe) if recipe else None)

    def _read_code(self) -> bool:
        if not self._line.strip().startswith("```"):
            return False
        end = self.i + 1
        while end < len(self.lines) and not self.lines[end].strip().startswith("```"):
            end += 1
        code = "\n".join(self.lines[self.i + 1:end])
        block = {"type": "codeBlock", "content": [_text(code)]} if code else {"type": "codeBlock"}
        return self._emit(block, advance=end + 1 - self.i)

    def _read_heading(self) -> bool:
        heading = _HEADING.match(self._line.strip())
        if not heading:
            return False
        level = 2 if len(heading.group(1)) <= 2 else 3
        return self._emit({"type": "heading", "attrs": {"level": level},
                           "content": inline(heading.group(2).strip())})

    def _read_rule(self) -> bool:
        return self._emit({"type": "horizontalRule"}) if _RULE.match(self._line) else False

    def _read_table(self) -> bool:
        if not (_TABLE_ROW.match(self._line.strip()) and self.i + 1 < len(self.lines)
                and _TABLE_RULE.match(self.lines[self.i + 1].strip())):
            return False
        end = self.i + 2
        while end < len(self.lines) and _TABLE_ROW.match(self.lines[end].strip()):
            end += 1
        rows = [line.strip() for line in self.lines[self.i:end]]
        return self._emit(_table(rows), advance=end - self.i)

    def _read_quote(self) -> bool:
        if not _QUOTE.match(self._line):
            return False
        end = self.i
        while end < len(self.lines) and _QUOTE.match(self.lines[end]):
            end += 1
        text = " ".join(_QUOTE.match(line).group(1) for line in self.lines[self.i:end])
        return self._emit({"type": "blockquote", "content": [_paragraph(text.strip())]},
                          advance=end - self.i)

    def _read_list(self) -> bool:
        if _BULLET.match(self._line):
            pattern, kind = _BULLET, "bulletList"
        elif _ORDERED.match(self._line):
            pattern, kind = _ORDERED, "orderedList"
        else:
            return False
        end = self.i
        while end < len(self.lines) and pattern.match(self.lines[end]):
            end += 1
        items = [{"type": "listItem",
                  "content": [_paragraph(pattern.match(line).group(1).strip())]}
                 for line in self.lines[self.i:end]]
        return self._emit({"type": kind, "content": items}, advance=end - self.i)


def markdown_blocks(markdown: str, recipes: list[dict] | None = None) -> list[dict]:
    """TipTap block nodes for an answer, charts placed where it marked them."""
    return _Reader(markdown, recipes or []).read()


def story_document(question: str, answer: str, recipes: list[dict], *,
                   quote: str = "", footnote: str = "") -> dict:
    """The stored document of a story made from one answered question."""
    content: list[dict] = []
    if quote.strip():
        content.append({"type": "blockquote", "content": [_paragraph(quote.strip())]})
    content.append({"type": "paragraph", "content": [
        _text(question.strip() or "Question", [{"type": "italic"}])]})
    content.extend(markdown_blocks(answer, recipes))
    if footnote:
        content.append({"type": "paragraph", "content": [_text(footnote, [{"type": "italic"}])]})
    return {"tiptap": {"type": "doc", "content": content}, "version": 2}


def abstract_of(answer: str, limit: int = 300) -> str:
    """The answer's first paragraph of prose, as plain text."""
    for block in re.split(r"\n\s*\n", answer):
        text = block.strip()
        if (not text or text.startswith(("#", "|", ">", "[[", "```"))
                or _BULLET.match(text) or _ORDERED.match(text) or _RULE.match(text)):
            continue
        plain = re.sub(r"\*\*|`|\[([^\]]+)\]\([^)]*\)", r"\1", text).replace("\n", " ")
        return plain if len(plain) <= limit else plain[:limit - 1].rsplit(" ", 1)[0] + "…"
    return ""
