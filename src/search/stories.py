"""Data stories in a search: matched in every language they are written in.

A story is found by its title, its summary and its tags, in the original and
in each translation: "violações" finds the story English readers find under
"rape". Each is scored on the scale fontem-api scores companies, acts and
data sets on (text.py, the same file in both), so the results page puts them
in one order.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from src.domain.report import Report
from src.search.text import Text, best_text, has_every_word

#: A story weighs as much as a data set, or a well-connected company:
#: fontem-api's 1 + IMPORTANCE_LIFT × weight(8), src/search/scoring.py.
LIFT = 1 + 2.0 * 8.0 / (8.0 + 5.0)
#: A match in the summary or the tags.
SUMMARY = 0.6
TRANSLATED = 0.97


@dataclass(frozen=True)
class StoryTexts:
    """A story and what it can be found by."""
    report: Report
    tags: list[str] = field(default_factory=list)
    #: (title, summary) of each translation.
    translations: list[tuple[str, str | None]] = field(default_factory=list)


@dataclass(frozen=True)
class StoryMatch:
    """A story that answers a query, and how well."""
    report: Report
    tags: list[str]
    score: float


def match(query: str, story: StoryTexts) -> StoryMatch | None:
    """``story`` scored for ``query``; None unless one of its languages has
    every word, between the title, the summary and the tags."""
    tags = " ".join(story.tags).replace("-", " ")
    texts = []
    for worth, title, summary in (
            (1.0, story.report.title, story.report.abstract),
            *((TRANSLATED, *translation) for translation in story.translations)):
        whole = " ".join(filter(None, (title, summary, tags)))
        if has_every_word(query, whole):
            texts += [Text(title or "", worth), Text(whole, worth * SUMMARY)]
    quality, _ = best_text(query, texts)
    if not quality:
        return None
    return StoryMatch(report=story.report, tags=story.tags, score=round(quality * LIFT, 4))


def ranked(query: str, stories: list[StoryTexts]) -> list[StoryMatch]:
    """The stories that answer ``query``, best first, then in the order given."""
    found = [m for m in (match(query, story) for story in stories) if m]
    return sorted(found, key=lambda m: -m.score)
