"""What a turn's look-ups returned, as files `calculate` can read.

The model sees a result cut to its budget, and used to copy the numbers it could
see into the calculator by hand, a column at a time, when it did not work them out
in its reasoning instead. Here the whole result is kept for the turn: a table as
CSV, anything else as the JSON it came as. Only this turn's, and only while it runs.
"""
from __future__ import annotations

import csv
import io
import json

#: The most a turn keeps. The oldest results go first: the model is working on
#: what it looked at last.
MAX_BYTES = 12 * 1024 * 1024


def _column_name(column) -> str:
    return str(column.get("name") if isinstance(column, dict) else column)


def _as_csv(parsed) -> tuple[str, int] | None:
    """(CSV text, rows) when a result is a table."""
    if not isinstance(parsed, dict):
        return None
    columns, rows = parsed.get("columns"), parsed.get("rows")
    if not isinstance(columns, list) or not isinstance(rows, list) or not columns:
        return None
    names = [_column_name(c) for c in columns]
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(names)
    for row in rows:
        if isinstance(row, dict):
            row = [row.get(name) for name in names]
        if not isinstance(row, list):
            return None
        writer.writerow(["" if v is None else v for v in row])
    return out.getvalue(), len(rows)


def _mention(shown: str, where: str) -> str:
    """Where the whole result is. First in an object, where a cut to the model's
    budget can't reach it, and as a field, so what parsed still does."""
    if shown.startswith("{") and not shown.startswith("{}"):
        return f'{{"saved_as": {json.dumps(where)}, {shown[1:]}'
    return f"{shown}\n[saved as {where}]"


class TurnFiles:
    """The files of one turn, named in the order they were made."""

    def __init__(self) -> None:
        self._files: dict[str, str] = {}
        self._made = 0

    def add(self, raw: str, shown: str) -> str:
        """Keep a result, and return what the model is shown of it, with where the
        rest is. `shown` as it came when there is nothing to keep (an error is no
        data)."""
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            parsed = None
        if not isinstance(raw, str) or (isinstance(parsed, dict) and parsed.get("error")):
            return shown
        self._made += 1
        table = _as_csv(parsed)
        if table is not None:
            name, text, note = f"q{self._made}.csv", table[0], f"{table[1]} rows"
        else:
            name, text, note = f"q{self._made}.json", raw, "JSON"
        if len(text) > MAX_BYTES:
            return shown
        self._files[name] = text
        while sum(len(t) for t in self._files.values()) > MAX_BYTES:
            del self._files[next(iter(self._files))]
        return _mention(shown, f"{name} ({note}): `calculate` can read it")

    def all(self) -> dict[str, str]:
        return dict(self._files)
