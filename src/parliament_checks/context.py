"""Where a claim was said, without who said it (owner, 2026-12-17).

A fact check is like reviewing a paper blind: it is given what was said and
enough around it to understand it (the subject of the debate, and the
paragraph the claim sits in), never the speaker's name, group or party. The
paragraph is the speech's own: the Parliament's English when the speech has
one, else the words as said. A long paragraph is cut to the sentences around
the claim. The speaker's name, group and party are taken out of it, where the
speech names them (as speakers often do: "on behalf of the PPE Group").
"""
from __future__ import annotations

import re

#: The most of a paragraph a check is given: the claim's sentences and their neighbours.
MAX_CHARS = 1_000
#: What the speaker's name, group or party is replaced by.
REDACTED = "[…]"
#: Affiliations that are no name: taking them out would take out ordinary words.
_NOT_NAMES = {"independent", "non-attached", "none", "-"}

_QUOTES = str.maketrans({"‘": "'", "’": "'", "‚": "'", "“": '"',
                         "”": '"', "„": '"', "«": '"', "»": '"'})
_SENTENCE_END = re.compile(r"(?<=[.!?;])\s+")
#: How speakers name their own group in passing: "on behalf of the Renew Group".
_ON_BEHALF = re.compile(
    r"\b(on behalf of )(?:the )?(?:(?!(?:my|our|the)\b)[\w/&'\u2019.-]+ ){1,6}?(group)\b",
    re.IGNORECASE)


def _fold(text: str) -> tuple[str, list[int]]:
    """Text as compared (one space, straight quotes, lower case), with where
    each of its characters came from."""
    folded, origin, blank = [], [], False
    for i, ch in enumerate(text):
        if ch.isspace():
            blank = bool(folded)
            continue
        if blank:
            folded.append(" ")
            origin.append(i)
            blank = False
        low = ch.translate(_QUOTES).lower()
        folded.append(low if len(low) == 1 else ch)
        origin.append(i)
    return "".join(folded), origin


def locate(text: str, quote: str) -> tuple[int, int] | None:
    """Where `quote` stands in `text`, whatever its spacing, quotation marks or
    case: (start, end), or None."""
    wanted, _ = _fold(quote or "")
    if not wanted:
        return None
    folded, origin = _fold(text or "")
    at = folded.find(wanted)
    if at < 0:
        return None
    return origin[at], origin[at + len(wanted) - 1] + 1


def passage(text: str, quote: str, limit: int = MAX_CHARS) -> str:
    """The paragraph of `text` the quote stands in, cut to the sentences
    around it when longer than `limit`; empty when the quote is not there."""
    span = locate(text, quote)
    if span is None:
        return ""
    start = text.rfind("\n", 0, span[0]) + 1
    end = text.find("\n", span[1])
    end = len(text) if end < 0 else end
    paragraph = text[start:end].strip()
    if len(paragraph) <= limit:
        return paragraph
    offset = text.index(paragraph, start)
    sentences, at = [], 0
    for piece in _SENTENCE_END.split(paragraph):
        begin = paragraph.index(piece, at)
        sentences.append((begin + offset, begin + offset + len(piece), piece))
        at = begin + len(piece)
    first = next(i for i, s in enumerate(sentences) if s[1] > span[0])
    last = next((i for i, s in enumerate(sentences) if s[1] >= span[1]), len(sentences) - 1)
    return " ".join(_around([s[2] for s in sentences], first, last, limit))


def _around(sentences: list[str], first: int, last: int, limit: int) -> list[str]:
    """Sentences first..last, and their neighbours on either side in turn (so
    the claim stays in the middle) while they fit in `limit`."""
    size = sum(len(s) + 1 for s in sentences[first:last + 1])
    before_next = True
    while first > 0 or last < len(sentences) - 1:
        grow_before = before_next if 0 < first and last < len(sentences) - 1 else first > 0
        grown = len(sentences[first - 1 if grow_before else last + 1]) + 1
        if size + grown > limit:
            break
        size += grown
        first, last = (first - 1, last) if grow_before else (first, last + 1)
        before_next = not grow_before
    return sentences[first:last + 1]


def redact(text: str, names: tuple[str, ...]) -> str:
    """`text` without the speaker's name, group or party, nor the group they
    speak on behalf of."""
    for name in sorted({n.strip() for n in names if n}, key=len, reverse=True):
        if len(name) < 3 or name.lower() in _NOT_NAMES:
            continue
        text = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", REDACTED, text, flags=re.IGNORECASE)
    return _ON_BEHALF.sub(lambda m: f"{m.group(1)}{REDACTED} {m.group(2)}", text)


# One argument per text the claim may stand in.
# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def context_of(text: str, text_en: str, quote: str, quote_en: str,
               names: tuple[str, ...]) -> str:
    """The passage a claim comes from, in English where the speech has it,
    without who said it."""
    found = passage(text_en, quote_en) if text_en and quote_en else ""
    return redact(found or passage(text, quote), names)


def for_the_check(debate_title: str, context: str) -> str:
    """What a check is told about where its claim was said."""
    parts = []
    if debate_title.strip():
        parts.append(f"A debate of the European Parliament on: {debate_title.strip()}")
    if context.strip():
        parts.append(f"The passage the text comes from: {context.strip()}")
    return "\n".join(parts)
