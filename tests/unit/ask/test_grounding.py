"""The figures in an answer, traced to the tool results (src/ask/grounding.py)."""
from __future__ import annotations

from src.ask.grounding import as_source, check, figures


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
        assert not report.untraced, prose


class TestWhatTheCalculatorPrints:
    """Its figures were listed as "not traced" on the page: a real answer's
    15.7 billion and 65.5 billion, from `EU total: EUR 65.51 billion`."""

    def _traced(self, answer, *sources):
        return not check(answer, list(sources)).untraced

    def test_a_scale_word_in_the_output_counts(self):
        assert self._traced("The EU would raise €65.5 billion.", "EU total: €65.51 billion per year")
        assert self._traced("Sweden raises €41.3bn.", "SE  41.3bn")
        assert self._traced("Sweden raises €41.3 billion.", "SE: €41.3B")

    def test_thousands_commas_in_the_output_count(self):
        assert self._traced("Its wealth is €14,657.2 billion.", "FR €14,657.2bn")
        assert self._traced("It has 14,657 adults.", "adults: 14,657")

    def test_a_table_already_in_billions_counts(self):
        assert self._traced("Germany raises €31.56 billion.", '{"rows": [["DE",31.56]]}')
        assert self._traced("France raises €817.9 billion.", "FR  817.870169")

    def test_a_remembered_round_figure_still_does_not(self):
        report = check("It would raise roughly €200 billion.", ['{"limit": 200, "sum": 92.25}'])
        assert report.traced == 0 and report.checked == 1

    def test_a_scaled_number_is_not_also_taken_as_a_bigger_one(self):
        assert not self._traced("It would raise €92.3 billion.", "EUR 92.3 million")

    def test_a_list_of_numbers_is_not_a_thousands_comma_mistake(self):
        assert self._traced("It reached 234.", "[1,234,567]")


class TestAsSource:
    def test_a_figure_traced_once_stays_traced_however_it_is_written(self):
        source = as_source("It came to €11.9 billion, and 1,234 contracts.")
        for text in ("About 11.9 billion euros.", "There were 1,234 contracts."):
            assert not check(text, [source]).untraced

    def test_keeping_an_untraced_figure_does_not_trace_it(self):
        source = as_source("It was 63.2%, and 22.1% before.", leave_out=["63.2%"])
        report = check("It was 63.2%, and 22.1% before.", [source])
        assert report.untraced == ["63.2%"] and report.traced == 1

    def test_prose_alone_would_not_have_traced_it(self):
        assert check("Foram 1.234,5 toneladas.", ["Foram 1.234,5 toneladas."]).untraced
        assert not check("Foram 1.234,5 toneladas.",
                         [as_source("Foram 1.234,5 toneladas.")]).untraced
