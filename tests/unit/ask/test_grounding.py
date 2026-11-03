"""The figures in an answer, traced to the tool results (src/ask/grounding.py)."""
from __future__ import annotations

from src.ask.grounding import check, figures


def values(text):
    return [f.values for f in figures(text)]


class TestFigures:
    def test_scale_words_multiply(self):
        assert values("€11.9 billion") == [(11.9e9,)]
        assert values("11,9 mil milhões") == [(11.9e9,)]
        assert values("3.2 Mio") == [(3.2e6,)]
        assert values("€5bn") == [(5e9,)]

    def test_separators_read_both_ways_when_ambiguous(self):
        assert values("1,234 contracts") == [(1234.0, 1.234)]
        assert values("1.234.567") == [(1234567.0,)]
        assert values("1.234.567,89") == [(1234567.89,)]

    def test_what_is_not_a_figure_is_skipped(self):
        assert values("In 2019 there were 3 claims") == []
        assert values("notice 484950-2019 and [[chart: 12 by year]]") == [(484950.0,)]
        assert values("see `MATCH (c) RETURN 42` and https://ted.europa.eu/123456") == []


class TestCheck:
    def test_a_rounded_figure_traces_to_the_exact_one(self):
        report = check("Spending reached €11.9 billion.",
                       ['{"total_eur": 11908167116.0}'])
        assert (report.checked, report.traced, report.untraced) == (1, 1, [])

    def test_a_share_written_as_a_percentage_traces_to_the_fraction(self):
        assert check("About 12% had one bidder.", ['{"rate": 0.1234}']).traced == 1

    def test_a_figure_the_tools_never_returned_is_listed(self):
        report = check("It cost 450 million euros and 1,904 contracts.",
                       ['{"contracts": 1904}'])
        assert report.checked == 2
        assert report.traced == 1
        assert report.untraced == ["450 million"]

    def test_no_figures_no_claims(self):
        assert check("Dargle does not hold this data.", []).as_dict() == {
            "checked": 0, "traced": 0, "untraced": []}


def test_a_negative_share_traces_whichever_minus_the_prose_used():
    """Sweden's bottom half holds -10.9%: a real figure the page called untraced."""
    source = ['{"rows": [["SE", -0.1087]]}']
    for prose in ("It holds −10.9% in Sweden.", "It holds 10.9% less than nothing."):
        report = check(prose, source)
        assert report.untraced == [], prose
