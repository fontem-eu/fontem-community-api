"""Did the figures in an answer come from the data?

The assistant is told that every figure must come from a tool result in the
turn. This checks it after the fact: each figure in the answer is looked for
among the numbers in the turn's tool results, allowing for the rounding a
writer does ("€11.9 billion" for 11,908,167,116) and for scale words in the
languages answers are written in. The count goes on the page next to the
answer; the figures that could not be traced are listed, not hidden.

It is a check on provenance, not on truth: a traced figure is one that came
out of Dargle's data, which is the claim the page makes.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

#: Words that multiply the figure before them. Lower-case; matched whole.
_SCALES = {
    "thousand": 1e3, "k": 1e3, "mil": 1e3, "tausend": 1e3, "mille": 1e3, "tys": 1e3,
    "million": 1e6, "millions": 1e6, "m": 1e6, "mn": 1e6, "mio": 1e6, "milhões": 1e6,
    "milhão": 1e6, "millones": 1e6, "millón": 1e6, "millionen": 1e6, "milioni": 1e6,
    "milione": 1e6, "mln": 1e6, "miljoen": 1e6, "milionů": 1e6, "millió": 1e6,
    "billion": 1e9, "billions": 1e9, "bn": 1e9, "b": 1e9, "mrd": 1e9, "md": 1e9,
    "milliarden": 1e9, "milliarde": 1e9, "milliards": 1e9, "milliard": 1e9,
    "mil milhões": 1e9, "mil millones": 1e9, "miliardi": 1e9, "miliardo": 1e9,
    "mld": 1e9, "miljard": 1e9, "miliard": 1e9, "miliardy": 1e9, "milliárd": 1e9,
    "trillion": 1e12, "tn": 1e12, "biliões": 1e12, "billones": 1e12, "billionen": 1e12,
}

_SCALE_WORDS = sorted(_SCALES, key=len, reverse=True)
_FIGURE = re.compile(
    r"(?<![\w.,/-])"                       # not inside an id, a date or a path
    r"(\d{1,3}(?:[.,   ]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?)"
    r"(?:\s?(%|" + "|".join(re.escape(w) for w in _SCALE_WORDS) + r")(?![\w]))?",
    re.IGNORECASE)
_NUMBER_IN_DATA = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")
#: What `calculate` prints for a reader: "EUR 65.51 billion", "14,657.2bn". The
#: figure is written from that, and is not the bare 65.51 the pattern above sees.
_WRITTEN_IN_DATA = re.compile(
    r"(?<![\w.,])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?:\s?(" + "|".join(re.escape(w) for w in _SCALE_WORDS) + r")(?!\w))?",
    re.IGNORECASE)
_SCALE_AFTER = re.compile(
    r"\s?(?:" + "|".join(re.escape(w) for w in _SCALE_WORDS) + r")(?!\w)", re.IGNORECASE)
#: A figure with fewer than this is not traced to a bare number by its digits
#: alone: "200 billion" must not trace to a `limit` of 200.
_DIGITS_TO_MATCH_BARE = 3
#: Things in an answer that hold digits but are not figures.
_NOT_PROSE = re.compile(r"\[\[chart[^\]]*\]\]|`[^`]*`|\(https?://[^)]*\)|https?://\S+")


@dataclass
class Figure:
    raw: str
    #: The readings of the figure: "1.234" could be one-point-two or twelve
    #: hundred, depending on the writer's locale. Any one matching counts.
    values: tuple[float, ...]
    #: Half the size of its last written digit: the rounding it may hide.
    tolerance: float
    percent: bool = False
    #: The same readings before their scale word, for a table already in billions.
    bare: tuple[float, ...] = ()
    bare_tolerance: float = 0.0


@dataclass
class GroundingReport:
    checked: int = 0
    traced: int = 0
    untraced: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"checked": self.checked, "traced": self.traced, "untraced": self.untraced[:10]}


def _reading(text: str, decimal: str | None) -> tuple[float, float] | None:
    """(value, tolerance) reading ``decimal`` as the decimal mark, None for
    no decimal mark at all (every separator a thousands one)."""
    if decimal:
        whole, _, frac = text.rpartition(decimal)
        number, tolerance = f"{re.sub(r'[.,]', '', whole)}.{frac}", 0.5 * 10 ** -len(frac)
    else:
        number, tolerance = re.sub(r"[.,]", "", text), 0.5
    try:
        return float(number), tolerance
    except ValueError:
        return None


def _decimal_marks(compact: str) -> list[str | None]:
    """Which separator could be the decimal mark: None means none of them.

    Both "." and "," present: the last is. One kind, used more than once:
    thousands. Used once before exactly three digits ("1,234"): either.
    """
    separators = set(re.findall(r"[.,]", compact))
    if not separators:
        return [None]
    if len(separators) == 2:
        return [compact[max(compact.rfind("."), compact.rfind(","))]]
    sep = separators.pop()
    if compact.count(sep) > 1:
        return [None]
    return [None, sep] if len(compact.rsplit(sep, 1)[1]) == 3 else [sep]


def _readings(digits: str) -> list[tuple[float, float]]:
    """(value, tolerance) for each way the written number can be read."""
    compact = re.sub(r"[\u00a0\u202f ]", "", digits)
    return [r for r in (_reading(compact, mark) for mark in _decimal_marks(compact)) if r]


def _figure(match: re.Match) -> Figure | None:
    """One matched number as a figure worth checking, or None."""
    digits, unit = match.group(1), (match.group(2) or "").lower()
    readings = _readings(digits)
    if not readings:
        return None
    first = readings[0][0]
    if not unit:
        # A year is written bare; "1,904" with a separator is a count. And a
        # bare number under ten counts things in the prose ("three claims").
        if (digits.isdigit() and 1900 <= first <= 2100) or first < 10:
            return None
    scale = _SCALES.get(unit, 1.0)
    tolerance = max(t for _, t in readings)
    in_a_table = scale > 1 and _significant_digits(digits) >= _DIGITS_TO_MATCH_BARE
    return Figure(raw=match.group(0).strip(),
                  values=tuple(v * scale for v, _ in readings),
                  tolerance=tolerance * scale,
                  percent=unit == "%",
                  bare=tuple(v for v, _ in readings) if in_a_table else (),
                  bare_tolerance=tolerance)


def _significant_digits(digits: str) -> int:
    """How much of a written number says something: 65.5 has three, 200 one."""
    written = re.sub(r"\D", "", digits).lstrip("0")
    return len(written if re.search(r"[.,]\d{1,2}$", digits) else written.rstrip("0"))


def figures(answer: str) -> list[Figure]:
    """The figures in an answer worth checking.

    Skipped: bare years, numbers under ten written without a unit (counts of
    things in the prose: "three claims", "2 charts"), and digits inside ids,
    dates, links, code and chart markers.
    """
    prose = _NOT_PROSE.sub(" ", answer)
    return [f for f in (_figure(m) for m in _FIGURE.finditer(prose)) if f is not None]


def data_numbers(sources: list[str]) -> list[float]:
    """Every number in the tool results, as written in their JSON."""
    out: list[float] = []
    for text in sources:
        for raw in _NUMBER_IN_DATA.findall(text or ""):
            try:
                # Unsigned: prose writes a negative share with a minus sign of
                # its own ("−10.9%") or in words, and the size is what's traced.
                out.append(abs(float(raw)))
            except ValueError:
                continue
        out.extend(_written_numbers(text or ""))
    return out


def _written_numbers(text: str) -> list[float]:
    """The numbers written for a reader: with a scale word, or thousands commas."""
    out = []
    for match in _WRITTEN_IN_DATA.finditer(text):
        digits, unit = match.group(1), match.group(2)
        if unit or "," in digits:
            out.append(float(digits.replace(",", "")) * _SCALES.get((unit or "").lower(), 1.0))
    return out


def _bare_numbers(sources: list[str]) -> list[float]:
    """The numbers with no scale word of their own: "92.3 million" is not 92.3."""
    out: list[float] = []
    for text in sources:
        for match in _NUMBER_IN_DATA.finditer(text or ""):
            if not _SCALE_AFTER.match(text, match.end()):
                out.append(abs(float(match.group(0))))
    return out


def _traced(figure: Figure, numbers: list[float], bare: list[float]) -> bool:
    for value in figure.values:
        tolerance = max(figure.tolerance, abs(value) * 1e-9)
        for n in numbers:
            if abs(n - value) <= tolerance:
                return True
            # A share stored as a fraction, written as a percentage.
            if figure.percent and abs(n * 100 - value) <= tolerance:
                return True
    return any(abs(n - value) <= figure.bare_tolerance for value in figure.bare for n in bare)


def as_source(answer: str, leave_out: list[str] | tuple[str, ...] = ()) -> str:
    """An answer's figures, written the way a source holds them, for its next version.

    A figure traced in one version is traced in the next, without looking it up
    again. As numbers, because prose doesn't always read as data: not "1.234,5", the
    way half of Europe writes it. `leave_out` is what could not be traced: keeping a
    figure doesn't make it traced.
    """
    return " ".join(f"{value:f}" for figure in figures(answer)
                    if figure.raw not in leave_out for value in figure.values)


def check(answer: str, sources: list[str]) -> GroundingReport:
    numbers = data_numbers(sources)
    bare = _bare_numbers(sources)
    report = GroundingReport()
    for figure in figures(answer):
        report.checked += 1
        if _traced(figure, numbers, bare):
            report.traced += 1
        elif figure.raw not in report.untraced:
            report.untraced.append(figure.raw)
    return report
